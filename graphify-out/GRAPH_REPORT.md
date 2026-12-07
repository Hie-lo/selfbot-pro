# Graph Report - selfbot-pro  (2026-12-06)

## Corpus Check
- 32 files · ~13,443 words
- Verdict: corpus is large enough that graph structure adds value.
- Unclassified: 1 file(s) not represented in the graph (top: (none) 1)

## Summary
- 387 nodes · 1096 edges · 14 communities (9 shown, 5 thin omitted)
- Extraction: 91% EXTRACTED · 9% INFERRED · 0% AMBIGUOUS · INFERRED: 94 edges (avg confidence: 0.89)
- Token cost: 0 input · 0 output

## Community Hubs (Navigation)
- Bot Handlers & Keyboards
- SQLite Database & Models
- Core Engine & Client Login
- Plugin Lifecycle Hooks
- Security & Rate Limiting
- LRUMessageCache
- plugin_manager.py
- Plugin Manager & Panel
- ORM Custom Types & Timezone
- Runtime Dependencies

## God Nodes (most connected - your core abstractions)
1. `BasePlugin` - 34 edges
2. `register_handlers()` - 33 edges
3. `get_session_factory()` - 32 edges
4. `get_or_create_user()` - 27 edges
5. `t()` - 16 edges
6. `_to_dict()` - 16 edges
7. `handle_phone_input()` - 15 edges
8. `Base` - 14 edges
9. `main_menu_kb()` - 14 edges
10. `get_client()` - 14 edges

## Surprising Connections (you probably didn't know these)
- `panel_cmd()` --calls--> `get_features()`  [EXTRACTED]
  plugins/panel.py → database/db.py
- `status_cmd()` --calls--> `get_features()`  [EXTRACTED]
  plugins/panel.py → database/db.py
- `list_banners()` --calls--> `get_banners_for_chat()`  [EXTRACTED]
  plugins/banner.py → database/db.py
- `on_message()` --calls--> `save_message_record()`  [EXTRACTED]
  plugins/timed_saver.py → database/db.py
- `enable_cmd()` --calls--> `get_client()`  [EXTRACTED]
  plugins/panel.py → core/client_manager.py

## Import Cycles
- None detected.

## Communities (14 total, 5 thin omitted)

### Community 0 - "Bot Handlers & Keyboards"
Cohesion: 0.11
Nodes (59): cb_back_main(), cb_code_back(), cb_code_cancel(), cb_code_digit(), cb_confirm_disconnect(), cb_connect(), cb_disconnect(), cb_features() (+51 more)

### Community 1 - "SQLite Database & Models"
Cohesion: 0.10
Nodes (42): clear_banners(), _configure_sqlite_connection(), create_user(), deactivate_banner(), delete_auto_response_rule(), delete_channel_route(), delete_session(), get_all_active_sessions() (+34 more)

### Community 2 - "Core Engine & Client Login"
Cohesion: 0.07
Nodes (24): cleanup_pending(), complete_2fa(), complete_login(), disconnect_all(), disconnect_client(), finalize_login(), _get_valid_pending(), _make_client() (+16 more)

### Community 3 - "Plugin Lifecycle Hooks"
Cohesion: 0.11
Nodes (6): ChannelMonitorPlugin, cmd_handler(), dice_emoji(), dice_normal(), persian_to_english(), on_message()

### Community 4 - "Security & Rate Limiting"
Cohesion: 0.13
Nodes (12): check_rate_limit(), hash_phone(), sanitize_filename(), sanitize_text(), validate_phone(), validate_telegram_chat_link(), validate_telegram_code(), validate_telegram_link() (+4 more)

### Community 5 - "LRUMessageCache"
Cohesion: 0.05
Nodes (13): AntiDeletePlugin, cache_message(), on_delete(), _extract_lightweight_media(), AutoResponsePlugin, cmd_handler(), spam_cmd(), BannerPlugin (+5 more)

### Community 6 - "plugin_manager.py"
Cohesion: 0.07
Nodes (12): _require(), AntiEditPlugin, BasePlugin, DicePlugin, HeartPlugin, PanelPlugin, SaveFromLinkPlugin, _run_ffmpeg() (+4 more)

### Community 7 - "Plugin Manager & Panel"
Cohesion: 0.19
Nodes (6): disable_plugin(), enable_plugin(), disable_cmd(), enable_cmd(), panel_cmd(), status_cmd()

### Community 8 - "ORM Custom Types & Timezone"
Cohesion: 0.21
Nodes (3): JSONEncodedText, TZDateTime, _utc_now()

## Knowledge Gaps
- **1 isolated node(s):** `requirements.txt (Runtime Dependencies)`
  These have ≤1 connection - possible missing edges or undocumented components. (Counts symbols only; 99 node(s) total have ≤1 connection when file, concept and rationale nodes are included.)
- **5 thin communities (<3 nodes) omitted from report** — run `graphify query` to explore isolated nodes.

## Suggested Questions
_Questions this graph is uniquely positioned to answer:_

- **Why does `BasePlugin` connect `plugin_manager.py` to `Plugin Lifecycle Hooks`, `Security & Rate Limiting`, `LRUMessageCache`?**
  _High betweenness centrality (0.105) - this node is a cross-community bridge._
- **Are the 28 inferred relationships involving `register_handlers()` (e.g. with `cb_back_main()` and `cb_code_back()`) actually correct?**
  _`register_handlers()` has 28 INFERRED edges - model-reasoned connections that need verification._
- **What connects `requirements.txt (Runtime Dependencies)` to the rest of the system?**
  _1 weakly-connected nodes found - possible documentation gaps or missing edges._
- **Should `Bot Handlers & Keyboards` be split into smaller, more focused modules?**
  _Cohesion score 0.10982456140350877 - nodes in this community are weakly interconnected._
- **Why does `AutoResponsePlugin` connect `LRUMessageCache` to `plugin_manager.py`?**
  _High betweenness centrality (0.046) - this node is a cross-community bridge._
- **Should `SQLite Database & Models` be split into smaller, more focused modules?**
  _Cohesion score 0.09887005649717515 - nodes in this community are weakly interconnected._
- **Why does `LRUMessageCache` connect `LRUMessageCache` to `plugin_manager.py`?**
  _High betweenness centrality (0.032) - this node is a cross-community bridge._
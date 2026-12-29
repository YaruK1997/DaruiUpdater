# DaruiUpdater 實際執行流程圖（`v0.6.1` 無頭瀏覽器架構）

> **版本**：`v0.6.1`
> **執行核心**：Playwright Persistent Context（預設 `headless: true`、`channel="chromium"`）

## 1. 端對端 ASCII 執行流程圖

```text
+------------------------------------------------------------------------------+
|  使用者入口: CLI (darui) / Textual TUI 4 視圖 / macOS launchd (worker 300s)  |
|  - darui browser login (首次有頭手動登入存 .runtime/browser_profile/ 0o700)  |
|  - darui browser status [--live] / scan / verify / confirm / worker run-due  |
+------------------------------------+-----------------------------------------+
                                     |
                                     v
+------------------------------------------------------------------------------+
|  1. 收件匣掃描與 EXIF 脫敏 (inbox_scanner.py + exif_reader.py)               |
|     - 唯讀 4 層掃描 media_inbox/ (<= 20 張，排除 GPSInfo/座標)               |
+------------------------------------+-----------------------------------------+
                                     |
                                     v
+------------------------------------------------------------------------------+
|  2. 複合搜尋輔助 (providers/composite.py)                                    |
|     - IG 2 層漏斗: L1 known_handles (0600+flock)                             |
|                    -> L2 Playwright 無頭 topsearch XHR / DOM (cache 900s)    |
|     - 外部併發: Bangumi + Wikipedia + Moegirl (5s Fail-Soft, 300ms Debounce) |
+------------------------------------+-----------------------------------------+
                                     |
                                     v
+------------------------------------------------------------------------------+
|  3. 嚴格校驗與文案渲染 (schemas.py + templates.py + verifier.py)             |
|     - Pydantic v2 strict=True, extra="forbid"                                |
|     - Jinja2 SandboxedEnvironment + StrictUndefined                          |
|     - events_calendar.yaml 日期 / 別名 / EXIF 誤差核對                       |
+------------------------------------+-----------------------------------------+
                                     |
                                     v
+------------------------------------------------------------------------------+
|  4. 兩階段人工核可 (execution/router.py + storage/approvals.py + db.py)      |
|     - SQLite .runtime/darui.db (0600, WAL, FK=ON)                            |
|     - stage_job(): PENDING_APPROVAL + CSPRNG 32B confirm_token (存 SHA256)   |
|     - confirm_job(): BEGIN IMMEDIATE 原子核銷 (TTL 900s)                     |
|       ├─ dry_run=True  -> 轉檔驗證 -> 清理 prepared/ -> DRY_RUN_DONE         |
|       ├─ ig_native     -> 無頭瀏覽器原生排程 -> SCHEDULED_ON_IG              |
|       └─ local_queue   -> SCHEDULED (交由 worker run-due 搶鎖執行)           |
+------------------------------------+-----------------------------------------+
                                     |
                                     v
+------------------------------------------------------------------------------+
|  5. 媒體前處理與無頭瀏覽器發布 (media_prep.py + browser_adapter.py)          |
|     - Pillow + pillow-heif -> 白底 sRGB JPEG (<= 8 MiB, 去 GPS)              |
|     - Playwright launch_persistent_context(.runtime/browser_profile, 0o700)  |
|     - 外部選擇器 config/ig_selectors.yaml + human_jitter(0.6..1.5s)          |
|     - 遇登入 / 2FA / CAPTCHA -> 截圖存 .runtime/screenshots/                 |
|                                 -> PAUSED_AUTH_REQUIRED (嚴禁繞過)           |
|     - finally: 強制清空 .runtime/prepared/<job_id>/                          |
+------------------------------------------------------------------------------+
```

## 2. Mermaid 核心流程圖

```mermaid
flowchart TD
    A["CLI / Textual TUI / launchd worker"] --> B["inbox_scanner + exif_reader (唯讀/脫敏GPS)"]
    B --> C["CompositeSearchProvider (L1 memory / L2 headless XHR-DOM + Wiki)"]
    B --> D["schemas + templates + verifier"]
    C --> D
    D -->|"通過 FR-02~04"| E["stage_job -> PENDING_APPROVAL + approval_token"]
    E --> F["confirm_job (BEGIN IMMEDIATE 原子核銷)"]
    F -->|"dry_run=True"| G["media_prep 驗證 -> DRY_RUN_DONE"]
    F -->|"ig_native"| H["InstagramBrowserAdapter -> SCHEDULED_ON_IG"]
    F -->|"local_queue"| I["SCHEDULED -> worker run-due 原子搶鎖"]
    I --> J["media_prep (<= 8 MiB JPEG)"]
    J --> K["Playwright Headless Browser (ig_selectors.yaml)"]
    K -->|"成功"| L["PUBLISHED -> publish_history (repost_seq)"]
    K -->|"登入/2FA/CAPTCHA"| M["PAUSED_AUTH_REQUIRED (截圖留存/禁繞過)"]
    K -.->|"finally"| N["清空 .runtime/prepared/<job_id>/"]
```

## 3. 首次啟用與維運步驟

1. 複製設定檔：`cp config/settings.example.yaml config/settings.yaml`
2. 首次人工登入：`.venv/bin/darui browser login`
3. 探測登入態：`.venv/bin/darui browser status --live`
4. 啟動 TUI 審核發文：`.venv/bin/darui tui`
5. 背景排程 worker：`.venv/bin/darui launchd install`

# 專案版本路線圖與規劃基準 (`docs/08_roadmap_and_plans.md`)

> **Single Source of Truth（規劃單一來源）**：本文件彙整 `DaruiUpdater` 後續所有版本之功能規劃、Hotfix 與已完成基準。**所有新增或修訂之版本計畫皆直接寫入本文件（最新版本置頂）**，`docs/00_task_dag.json` 仍專供 `tools/router.py` 執行期讀寫。
>
> **架構轉向決策（`v0.6.0`）**：取消官方 Instagram Graph API `v22.0` 與 R2/S3 雲端暫存，全面改以 **Playwright Persistent Context 無頭瀏覽器**直接操作 Instagram Web（首次 `darui browser login` 手動有頭登入保存 session，後續全無頭執行）。
>
> **跨專案整併備註**：已承接舊版 `local-agent-up` 遺留價值項目（`v0.6.1`、`v0.7.0`、`v0.8.0`），並明確放棄所有本地模型相關項目（`llama.cpp` / Gemma 4 E4B / `gemini_bridge` / `v0.7.5` Thinking 熱切換 / `v0.8.0` 視覺選圖）。

---

## 版本狀態總覽

| 版本 | 優先序 | 規劃主題 | 預估工時 | 狀態 | 備註 / 承接來源 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **`v0.8.0`** | `P3` | 選配 `chrome-devtools-mcp` 改版排錯伴生 & Reels / Threads 無頭自動化評估 | 1–2 天 | `ROADMAP` | 承接原 `local-agent-up v0.10.0` |
| **`v0.7.0`** | `P2` | 作品／角色標籤組記憶庫（`hashtag_presets.local.yaml`）與 TUI 原圖預覽／首圖排序 | 1–1.5 天 | `ROADMAP` | 承接原 `local-agent-up v0.9.0` |
| **`v0.6.1`** | `P1` | 維運穩定度強化：2027 全年場次日曆、Playwright Profile 鎖檔自癒、Selector 巡檢與批量錯開排程 | 1–1.5 天 | `ROADMAP` | 承接原 `local-agent-up v0.7.3`（對齊無頭瀏覽器架構） |
| **`v0.6.0`** | `P0` | 純 Playwright 無頭瀏覽器重構：移除官方 Graph API 與 R2/S3 暫存，新增 `darui browser login/status` | — | **`COMPLETED`** | `auto/dev@8534316`（淨刪 6,289 行、`221 passed`、Stage 4 `Exit 0`） |
| **`v0.5.0`** | — | R2 / S3 正式 `TempMediaStorage`、`darui auth init`、`settings.yaml` 嚴格載入 | — | `SUPERSEDED` | 曾於 `e1739d7` 完成，已依無頭瀏覽器決策由 `v0.6.0` 取代 |
| **`v0.4.0+`** | — | 零本地 LLM 確定性 CLI / Textual 4 視圖 TUI / SQLite 原子核可 | — | **`COMPLETED`** | 基準點 `main@46692b4`（覆蓋率 `94%`、Stage 3B/4 `Exit 0`） |

```text
  [v0.4.0+ COMPLETED] ──► [v0.5.0 SUPERSEDED] ──► [v0.6.0 COMPLETED] ──► [v0.6.1 P1] ──► [v0.7.0 P2] ──► [v0.8.0 P3]
   確定性核心/TUI/閘門     R2/S3 + Graph API        Playwright 無頭重構     2027 場次日曆    標籤組記憶庫     DevTools 排錯
   main@46692b4 (94%)     e1739d7 (已取代)         auto/dev@8534316       鎖檔自癒+巡檢    原圖 QuickLook   Reels / Threads
                                                   221 passed / Exit 0    批量錯開排程     草稿首圖排序     無頭擴充評估
```

---

## `[v0.8.0]` 選配 `chrome-devtools-mcp` 排錯伴生 & 多媒體／平台擴充評估（P3・Roadmap｜預估 1–2 天）

> 承接原 `local-agent-up v0.10.0`。僅於 IG 前端改版排錯或 DOM selector 漂移除錯時按需啟用，**絕不介入日常無頭發佈流程**。

- **選配 `chrome-devtools-mcp` 開發／改版排錯 Runbook**：
  - 強制啟用 `--no-usage-statistics --no-performance-crux`（選配 `--slim`）。
  - **資安紅線**：嚴禁 `--autoConnect` 誤掛個人日常 Chrome；`evaluate_script` 須經人工核准。
  - 產出改版排錯 Runbook，快速定位 `config/ig_selectors.yaml` 的 EN / ZH-TW / JA 漂移。
- **多媒體與雙平台擴充評估**：
  - 評估 Reels 影片（`.mp4` / `.mov`）之無頭瀏覽器上傳流程、轉碼等待與檔案大小限制。
  - 評估 Threads Web 無頭雙平台共發之 Adapter 抽象邊界與文案範本相容性。

---

## `[v0.7.0]` 作品／角色標籤組記憶庫與 TUI 原圖預覽／首圖排序（P2・Roadmap｜預估 1–1.5 天）

> 承接原 `local-agent-up v0.9.0`。強化 TUI 審稿效率與標籤一致性，**維持 `media_inbox/` 原始照片零異動**。

```text
  config/hashtag_presets.local.yaml (0o600 + flock, gitignored)
        │  (與既有 known_handles.local.yaml 的 default_hashtags 互補)
        ▼
  TUI Inbox & Drafts View
    ├─ 一鍵勾選套用作品／角色標籤組（嚴守 <= 30 標籤 & <= 2200 字）
    ├─ 快捷鍵呼叫 macOS QuickLook / Preview 唯讀檢視原圖
    └─ 草稿層調整輪播首圖順序（media_inbox/ 原檔零異動）
```

- **作品／角色標籤組記憶庫**：
  - 新增 `config/hashtag_presets.local.yaml`（`0o600`、`fcntl.flock`、原子置換、列 `.gitignore`）。
  - 與既有 `src/darui/storage/known_handles.py` 的 `default_hashtags` 互補，支援依作品／角色 ID 儲存與套用。
  - 合併後嚴守 `<= 30` Hashtag 與 `<= 2200` 字元上限，並保留人工確認狀態。
- **TUI 原圖快速預覽與草稿首圖排序**：
  - 支援快捷鍵呼叫 macOS `qlmanage -p` / Preview 唯讀開啟當前批次原圖。
  - 支援於草稿 JSON／SQLite 內調整輪播順序（`ordered_media_paths`），**絕不改名或搬移 `media_inbox/` 原檔**。
- **預計觸及檔案**：
  - `src/darui/storage/hashtag_presets.py`（新）
  - `src/darui/tui/app.py`
  - `tests/unit/test_hashtag_presets.py`（新）

---

## `[v0.6.1]` 維運穩定度強化：2027 場次日曆、Playwright Profile 鎖檔自癒、Selector 巡檢與批量錯開排程（P1・Roadmap｜預估 1–1.5 天）

> 承接原 `local-agent-up v0.7.3`，全面對齊 `v0.6.0` 的 Playwright Persistent Context 無頭架構。

- **補齊 2027 全年台灣場次日曆（`config/events_calendar.yaml`）**：
  - 2027 目前僅收錄 `FF48`；補齊 CWT / CWT-T / CWT-K / PF / CCF 2027 已知場次，維持既有 `days: {1: "YYYY-MM-DD"}` schema 與 `exif_max_day_diff: 1` 驗證。
- **Playwright Profile 鎖檔／孤兒進程偵測自癒**：
  - 僅檢查專案專用 `.runtime/browser_profile/`（`ps -ww` + macOS `/private/*` 正規化，**絕不觸碰個人 Chrome**）。
  - 啟動前遇已無存活進程之 `SingletonLock` / `SingletonSocket` 鎖檔時安全清理並記錄警告。
- **IG UI Selector 唯讀巡檢（`darui health check-selectors`）**：
  - 以無頭模式唯讀檢測 `config/ig_selectors.yaml` 在 EN / ZH-TW / JA 語系下的關鍵側欄與 Modal selector（**0 寫入、0 點擊發文**）。
  - 結果同步顯示於 TUI `[H]` Health 視圖（含漂移警告燈號）。
- **TUI 批量錯開排程**：
  - 對同 Coser 多批次提供起始時間＋等距小時數試算，逐批帶入既有手動確認發佈時間彈窗（不跳過人工核可）。
- **預計觸及檔案**：
  - `config/events_calendar.yaml`
  - `src/darui/execution/browser_adapter.py`
  - `src/darui/cli.py`
  - `src/darui/tui/app.py`
  - 對應單元／整合測試

---

## `[v0.6.0]` 純 Playwright 無頭瀏覽器重構（Completed @ `auto/dev@8534316`）

> 取消官方 Graph API `v22.0` 與 R2/S3 雲端暫存，大幅降低外部帳號申請、圖床成本與 Token 續期維運複雜度。

```text
  首次有頭登入: darui browser login (headless=False)
        │
        ▼
  .runtime/browser_profile/ (0o700, Playwright Persistent Context)
        │
        ▼ 後續全部 headless=True
  stage_job → confirm_job (BEGIN IMMEDIATE 原子核銷) → worker run-due
        │
        ▼
  prepare_media() → InstagramBrowserAdapter (config/ig_selectors.yaml)
        ├─ 成功 → PUBLISHED / SCHEDULED_ON_IG → publish_history
        ├─ 登入/2FA/CAPTCHA → 截圖存 .runtime/screenshots/ → PAUSED_AUTH_REQUIRED
        └─ finally → 清空 .runtime/prepared/<job_id>/
```

- **已移除模組與指令**：
  - 刪除 `src/darui/execution/ig_graph_client.py`、`src/darui/storage/temp_storage.py`、`src/darui/execution/cdp_adapter.py` 及對應舊測試。
  - SQLite 移除 `media_staging_log` 表；`launchd` 移除 `token-refresh` plist（僅保留 `worker` 300s 排程）。
  - CLI 移除 `darui auth`、`darui storage` 子指令與 `--token-path` / `--allow-cdp-fallback` 參數。
  - `DomainGuard` 移除 `graph.instagram.com` / `graph.facebook.com`，僅保留 `www.instagram.com`、`i.instagram.com` 與 Wiki / Bangumi。
- **新增與重構項目**：
  - 新增 `src/darui/execution/browser_adapter.py`（`InstagramBrowserAdapter`：`publish_post`、`schedule_native_post`、`interactive_login`、`check_session_health`）。
  - CLI 新增 `darui browser login` 與 `darui browser status [--live]`；`confirm` 與 `worker run-due` 支援 `--headed` 除錯。
  - `config/settings.example.yaml` 與 `src/darui/core/settings.py` 改為 `browser:`（`headless`, `profile_dir`, `action_timeout_ms`, `search_timeout_ms`, `timezone`, `viewport_*`）與 `execution.max_retries`。
  - IG 搜尋漏斗精簡為 2 層（L1 `known_handles` → L2 `PlaywrightIgBrowserBackend`：`browser_xhr` / `browser_dom`）。
  - TUI `[H]` Health 視圖改顯示 Playwright 設定檔狀態、`ig_selectors.yaml` 探測與 `launchd` Worker plist。
- **驗證結果**：
  - `.venv/bin/pytest -q --tb=short`：**`221 passed in 18.33s`**
  - `.venv/bin/python tools/run_stage4.py`：**`Exit 0`**（0 Secrets / 0 Critical-High-Medium）
  - `src/` 舊符號掃描：`CLEAN_SRC`（0 殘留）；淨刪 **6,289 行**程式碼（`33 files changed, +1934 / -8223`）。

---

## `[v0.5.0]` R2 / S3 正式 `TempMediaStorage`、`darui auth init` 與 Graph API `v22.0`（Superseded @ `e1739d7`）

- 曾於 `auto/dev@0ffd717`（功能 commit `e1739d7`）完成純 Python AWS SigV4 `S3CompatibleStorage`、`darui auth init`、`darui storage cleanup-orphans` 與嚴格 `config/settings.yaml` Loader（當時 `288 passed`、Stage 4 `Exit 0`）。
- 隨後依「取消官方 API 串接、改採無頭瀏覽器執行」之架構決策，於 **`v0.6.0`**（`auto/dev@8534316`）完整取代並移除官方 API 與雲端暫存層，僅保留嚴格 `config/settings.yaml` Loader（改為 `BrowserSettings`）。

---

## `[v0.4.0+]` 零本地 LLM 確定性 CLI / TUI 基準（Completed @ `main@46692b4`）

- **核心與安全基準（`v0.4.0`）**：
  - Pydantic v2 `strict=True, extra="forbid"`、Jinja2 Sandbox 文案範本、`events_calendar.yaml` 與 EXIF 誤差驗證、GPS 脫敏與白底 sRGB JPEG `<= 8 MiB` 轉檔。
  - SQLite `.runtime/darui.db`（`0o600`, WAL, FK=ON）、兩階段一次性 `confirm_token`（32B CSPRNG / SHA-256 / TTL `900s`）、`BEGIN IMMEDIATE` 原子核銷與搶鎖、`launchd` 排程與 Docker 非 root `/healthz` 探針。
  - 閘門驗證：全量覆蓋率 **`94%`**、10 大核心模組 `>= 95%`、`AC 39/39`、`EC 62/62`、Stage 3B `Exit 0`、Stage 4 `Exit 0`（0 Secrets / 0 Critical-High-Medium）。
- **`v0.4.0` 後最新 `main` 強化（`6d1a63b` → `46692b4`）**：
  1. SQLite Schema 自動初始化（TUI、`stage_job`、`worker` 查詢前確保建表）。
  2. 表單編輯與選擇建議即時存草稿，並支援 `Ctrl+S` 顯式存檔。
  3. 排程、發佈時間統一以 `UTC+8` 顯示。
  4. `stage` 進佇列前強制彈出「手動確認發佈時間」視窗（`[P]`）。
  5. 補齊 TUI `[A]` 與 CLI `darui confirm <job_id> <confirm_token>` 原子核可入口。

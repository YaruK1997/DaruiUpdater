# DaruiUpdater 分階段實作計畫（Stage 1）

> **文件版本**：`v0.4.0-draft`  
> **建立日期**：2026-12-25  
> **對應規格**：[01_spec.md](file:///Users/yaru/Desktop/side-project/DaruiUpdater/docs/01_spec.md)  
> **執行原則**：本文件僅供階段 2 核可後按序執行；Stage 1 不建立任何程式碼或設定檔。

---

## 1. 建議目錄結構與移植來源對照

```text
DaruiUpdater/
├── pyproject.toml                       # 依賴：pydantic>=2, jinja2, textual, httpx, pillow, pillow-heif, pyyaml, rapidfuzz, playwright
├── config/
│   ├── events_calendar.yaml             # [移植自 local-agent-up/config/events_calendar.yaml]
│   ├── known_handles.yaml.example       # [移植自 local-agent-up/config/known_handles.yaml.example]
│   ├── ig_selectors.yaml                # [移植自 local-agent-up/src/platforms/instagram.py] EN/ZH-TW/JA DOM Selector
│   └── settings.example.yaml            # 移除 llama/bridge 區塊，保留 IG/CDP/排程/路徑設定
├── templates/
│   └── ig_cosplay_event_v1.yaml         # 欄位宣告 + Jinja2 內文範本（從舊 YAML 範本改寫）
├── src/darui/
│   ├── core/
│   │   ├── schemas.py                   # Pydantic v2 strict=True, extra="forbid" + 錯誤信封
│   │   ├── guards.py                    # [移植改寫自 local-agent-up/src/browser/guards.py] DomainGuard / MediaGuard
│   │   ├── exif_reader.py               # [移植自 local-agent-up/src/social/exif_reader.py] GPS 脫敏 EXIF
│   │   ├── inbox_scanner.py             # [移植改寫自 local-agent-up/src/social/inbox_discovery.py] 2 層掃描 + 20 張上限
│   │   ├── templates.py                 # Jinja2 引擎 + Hashtag/Mention 正規化（無殘留大括號）
│   │   ├── verifier.py                  # [移植改寫自 local-agent-up/src/social/verifier.py] 日曆與 EXIF 誤差核對
│   │   └── media_prep.py                # Pillow sRGB JPEG 轉檔（<= 8MB，原圖唯讀）
│   ├── storage/
│   │   ├── db.py                        # SQLite (0600, WAL, busy_timeout=5000) + 5 表遷移
│   │   ├── approvals.py                 # 單次 confirm_token（CSPRNG + SHA-256 + TTL 900s）
│   │   ├── history.py                   # [移植演算法自 local-agent-up/src/social/publish_history.py] 集合指紋
│   │   ├── temp_storage.py              # TempMediaStorage Protocol + LocalMockStorage
│   │   └── known_handles.py             # 0600 + flock + rapidfuzz 記憶庫讀寫
│   ├── providers/
│   │   ├── base.py                      # SearchItem / SearchResponse / SearchProvider Protocol
│   │   ├── ig_funnel.py                 # L1 本機 + L2 Business Discovery + L3 CDP XHR/DOM (15m TTL)
│   │   ├── external_wiki.py             # httpx Bangumi + MediaWiki OpenSearch（Fail-Soft）
│   │   └── composite.py                 # asyncio.gather 併發合併與降級標記
│   ├── execution/
│   │   ├── ig_graph_client.py           # 官方 Graph API（容器輪詢/輪播/collaborators/user_tags/Token 續期）
│   │   ├── cdp_adapter.py               # [參考 local-agent-up/src/browser/cdp_controller.py & instagram.py] :9222 補位軌
│   │   └── router.py                    # Hybrid Execution Router + 認證暫停 + 暫存清理 finally
│   ├── scheduler/
│   │   ├── service.py                   # 錯開時間計算、atomic run-due 搶鎖、狀態機轉移
│   │   └── launchd.py                   # macOS launchd plist 產生器（5m worker + 30d token refresh）
│   ├── tui/
│   │   ├── app.py                       # Textual 4 視圖主程式
│   │   └── styles.tcss                  # 排版樣式
│   └── cli.py                           # CLI 入口（scan / verify / worker run-due / auth refresh-token / tui）
└── tests/
    ├── unit/
    └── integration/
```

---

## 2. 分階段實作任務拆解（TASK-01 至 TASK-12）

### Phase 1：骨架、嚴格驗證與離線核心

#### `TASK-01`：建立專案骨架與設定檔範例
- **前置相依**：無
- **對應規格**：`NFR-04`、`NFR-08`
- **檔案清單**：`pyproject.toml`、`.gitignore`、`config/events_calendar.yaml`、`config/known_handles.yaml.example`、`config/ig_selectors.yaml`、`config/settings.example.yaml`、`src/darui/__init__.py`
- **實作要點**：
  - 宣告 Python `>=3.11` 與核心依賴（含 `pillow-heif`、`playwright`，不含 `google-antigravity` 與任何本地模型套件）。
  - `.gitignore` 必列 `.runtime/`、`media_inbox/`、`config/known_handles.local.yaml`、`config/settings.yaml`。
  - 移植 `events_calendar.yaml`（補 `exif_max_day_diff` 與 `aliases`）與 `known_handles.yaml.example`。
  - `config/settings.example.yaml` 預設 `search.enable_business_discovery: false` 與 `execution.allow_cdp_fallback: false`。
- **驗證指令**：`python3 -m pip install -e ".[dev]" && pytest --collect-only`
- **預期結果**：Exit Code `0`，無安裝錯誤，不含 `llama` / `google-antigravity` 依賴。

#### `TASK-02`：嚴格 Schema、錯誤信封與基礎安全 Guard
- **前置相依**：`TASK-01`
- **對應規格**：`FR-02`（`AC-06`–`AC-10`, `AC-39`, `EC-07`–`EC-10`）、`FR-09`（`AC-35`, `EC-50`–`EC-52`）
- **檔案清單**：`src/darui/core/schemas.py`、`src/darui/core/guards.py`、`tests/unit/test_schemas.py`、`tests/unit/test_guards.py`
- **實作要點**：
  - 全模型採 `ConfigDict(strict=True, extra="forbid")`，實作 `PostPayload`、`ExecutionOptions`、Handle（不含 `@`）與 TUI 專屬 `normalize_tui_handle()` 函式。
  - 移植並擴充 `DomainGuard`（精確 HTTPS 白名單，禁 `http://` 與內嵌帳密）與 `MediaGuard`（禁 `..`、逃逸 symlink、單檔 ≤ 100 MB、限靜態圖片副檔名）。
  - 實作統一 `DaruiError`、`DaruiValidationError` 與 `ValidationErrorEnvelope` JSON 轉換器，以及同時遮蔽 Bearer Header 與 `access_token=` Query Param 之 Log Filter。
- **驗證指令**：`pytest tests/unit/test_schemas.py tests/unit/test_guards.py -q`
- **預期結果**：Exit Code `0`，`T-R1-AC-06`、`AC-09` 與 `T-R2-AC-07`、`AC-08`、`AC-10`、`AC-35`、`AC-39` 全數通過。

#### `TASK-03`：收件匣兩層掃描與 GPS 脫敏 EXIF 讀取
- **前置相依**：`TASK-02`
- **對應規格**：`FR-01`（`AC-01`–`AC-05`, `EC-01`–`EC-06`）、`NFR-01`、`NFR-05`、`NFR-06`
- **檔案清單**：`src/darui/core/exif_reader.py`、`src/darui/core/inbox_scanner.py`、`tests/unit/test_exif_reader.py`、`tests/unit/test_inbox_scanner.py`
- **實作要點**：
  - 移植 `exif_reader.py`，確保只讀標頭且強制剔除 `GPSInfo` 與經緯度欄位。
  - 實作 `discover_inbox_batches(...) -> ScanReport`（含 `root_files_ignored`、`depth_exceeded_ignored`）與 `merge_batch_fields(...)` 4 層覆蓋。
  - `batch_meta.yaml` 16 白名單鍵檢查（≤ 64 KB、`yaml.safe_load`）、11..20 張黃燈 `carousel_over_10_warning` 與 >20 張阻擋 `EXCEEDS_CAROUSEL_LIMIT`。
- **驗證指令**：`pytest tests/unit/test_exif_reader.py tests/unit/test_inbox_scanner.py -q`
- **預期結果**：Exit Code `0`，原圖前後 SHA-256 零異動，200 張掃描耗時 `<= 3000 ms`。

#### `TASK-04`：Jinja2 文案範本引擎與標籤正規化
- **前置相依**：`TASK-02`
- **對應規格**：`FR-03`（`AC-11`–`AC-13`, `EC-11`–`EC-15`）
- **檔案清單**：`templates/ig_cosplay_event_v1.yaml`、`src/darui/core/templates.py`、`tests/unit/test_templates.py`
- **實作要點**：
  - YAML 宣告範本 metadata 與 Jinja2 body（`SandboxedEnvironment`、`StrictUndefined`），支援條件區塊與多版型。
  - 輸出自動補單一 `@`（避免 `@@`）、Hashtag 不分大小寫去重（1..30）、`@mention` 上限 20、總字數 ≤ 2200、禁止殘留 `{` 或 `}`。
- **驗證指令**：`pytest tests/unit/test_templates.py -q`
- **預期結果**：Exit Code `0`，`T-R1-AC-11` 與 `T-R2-AC-12`–`AC-13` 全數通過。

#### `TASK-05`：場次日曆交叉核對與防錯校驗器
- **前置相依**：`TASK-03`、`TASK-04`
- **對應規格**：`FR-04`（`AC-14`–`AC-16`, `EC-16`–`EC-21`）
- **檔案清單**：`src/darui/core/verifier.py`、`tests/unit/test_verifier.py`
- **實作要點**：
  - 移植 `verifier.py` 純邏輯：核對 `events_calendar.yaml` 日期、EXIF 誤差預設 `±1` 天、必含 `#{event_code_lower}`、攔截跨場次衝突標籤。
  - 保留可注入之 `handle_verifier` 回呼介面（逾時 5 秒重試 1 次失敗降級 warning）。
- **驗證指令**：`pytest tests/unit/test_verifier.py -q`
- **預期結果**：Exit Code `0`，`T-R1-AC-14` 與 `T-R2-AC-15`–`AC-16` 全數通過。

---

### Phase 2：媒體前處理、儲存層與防重發帳本

#### `TASK-06`：Pillow 圖片前處理與 `TempMediaStorage` Protocol + Mock
- **前置相依**：`TASK-02`
- **對應規格**：`FR-06`（`AC-22`–`AC-24`, `EC-29`–`EC-35`）、`NFR-05`、`NFR-06`
- **檔案清單**：`src/darui/core/media_prep.py`、`src/darui/storage/temp_storage.py`、`tests/unit/test_media_prep.py`、`tests/unit/test_temp_storage.py`
- **實作要點**：
  - 實作 `prepare_media(...) -> PrepareMediaResult(items, warnings)`：`ImageOps.exif_transpose`、整合 `pillow-heif` 解碼 HEIC、RGBA 填白底 `#FFFFFF` 轉 sRGB JPEG（去 GPS）、置中裁切支援 `1:1`/`4:5`/`16:9`、`"original"` 比例越界寫 `ASPECT_RATIO_OUT_OF_IG_RANGE` warning、≤ 8 MB 自適應壓縮（品質 92→60、縮邊 1440→1080px），輸出至 `.runtime/prepared/<job_id>/`。
  - 實作 `TempMediaStorage` Protocol 與 `LocalMockStorage`（寫入 `.runtime/mock_storage/` 並回傳 `https://mock.local.invalid/...`）。
- **驗證指令**：`pytest tests/unit/test_media_prep.py tests/unit/test_temp_storage.py -q`
- **預期結果**：Exit Code `0`，15 MB RGBA PNG 轉檔後 `<= 8 MB` 且原檔 SHA-256 不變。

#### `TASK-07`：SQLite 儲存層、單次核可 Token 與 SHA-256 歷史帳本
- **前置相依**：`TASK-02`
- **對應規格**：`FR-08`（`AC-29`、`AC-30`, `EC-45`, `EC-49`）、`FR-07`（`AC-25`, `AC-27`, `EC-36`, `EC-40`, `EC-41`）、`NFR-04`
- **檔案清單**：`src/darui/storage/db.py`、`src/darui/storage/approvals.py`、`src/darui/storage/history.py`、`tests/unit/test_sqlite_storage.py`
- **實作要點**：
  - 建立 `.runtime/darui.db`（強制 `chmod 0o600`、`PRAGMA foreign_keys=ON`、`WAL`、`busy_timeout=5000`）與 5 張資料表（含 `SCHEDULED_ON_IG`、`DRY_RUN_DONE`、`lease_until_utc`、`execution_options_json`、`publish_history.repost_seq` 無 `UNIQUE` 約束並建 `idx_publish_history_fp`）。
  - 實作單次 `confirm_token`（CSPRNG 32 bytes、存 SHA-256、TTL 900 秒、綁定 `job_id` 與 `payload_sha256`、`BEGIN IMMEDIATE` 原子消費）。
  - 移植順序無關 SHA-256 集合指紋算法（保留重複檔、`"\n"` 串接）並支援 `force_redraft` 遞增 `repost_seq`。
- **驗證指令**：`pytest tests/unit/test_sqlite_storage.py -q`
- **預期結果**：Exit Code `0`，`stat.S_IMODE` 為 `0o600`，併發 double-confirm 僅 1 次成功。

---

### Phase 3：複合搜尋與混合雙軌執行引擎

#### `TASK-08`：複合搜尋系統（IG 三層漏斗 + Wiki / Bangumi）
- **前置相依**：`TASK-07`
- **對應規格**：`FR-05`（`AC-17`–`AC-21`, `EC-22`–`EC-28`）、`NFR-02`、`NFR-03`
- **檔案清單**：`src/darui/storage/known_handles.py`、`src/darui/providers/base.py`、`src/darui/providers/ig_funnel.py`、`src/darui/providers/external_wiki.py`、`src/darui/providers/composite.py`、`tests/unit/test_providers.py`
- **實作要點**：
  - 實作 `known_handles.local.yaml`（`0600` + `flock` + `rapidfuzz`）。
  - 實作 IG L1 → L2（Business Discovery）→ L3（CDP XHR 攔截優先、DOM 備援、15 分鐘 SQLite 快取）。
  - 實作 `httpx.AsyncClient` Bangumi 與 MediaWiki 非同步搜尋（5 秒逾時、`asyncio.gather` Fail-Soft、放行 `CancelledError`）。
- **驗證指令**：`pytest tests/unit/test_providers.py -q`
- **預期結果**：Exit Code `0`，L1 命中耗時 `<= 50 ms` 且外部呼叫次數 `== 0`；模擬 Bangumi 503 時其他來源正常回傳。

#### `TASK-09`：官方 Instagram Graph API Client 與 Token 續期
- **前置相依**：`TASK-06`、`TASK-07`
- **對應規格**：`FR-07`（`AC-26`）、`FR-09`（`AC-34`, `EC-53`–`EC-55`）
- **檔案清單**：`src/darui/execution/ig_graph_client.py`、`tests/unit/test_ig_graph_client.py`
- **實作要點**：
  - 支援 `https://graph.instagram.com/v22.0` 單圖與 2..20 張輪播兩階段建立（子容器帶 `user_tags` → 輪詢 `FINISHED` → 父容器帶 `caption` 與 `collaborators` → `media_publish` → 查 `permalink`）。
  - 支援選配 `graph.facebook.com/v22.0` Business Discovery（僅當含 `fb_graph_token` 且設定開啟）與 `graph.instagram.com/refresh_access_token` 原子更新（`0o600` + `flock` + 日誌遮蔽）。
- **驗證指令**：`pytest tests/unit/test_ig_graph_client.py -q`
- **預期結果**：Exit Code `0`，Mock 測試驗證輪播呼叫順序、Token 權限 `0o600` 與零明文洩漏。

#### `TASK-10`：Chrome CDP 補位軌 Adapter 與 Hybrid Execution Router
- **前置相依**：`TASK-08`、`TASK-09`
- **對應規格**：`FR-07`（`AC-26`, `AC-28`, `EC-37`–`EC-42`）
- **檔案清單**：`src/darui/execution/cdp_adapter.py`、`src/darui/execution/router.py`、`tests/integration/test_router.py`
- **實作要點**：
  - 參考 `local-agent-up/src/browser/cdp_controller.py` 與 `instagram.py` 實作 `:9222` 補位能力，所有 DOM Selector 統一讀取 `config/ig_selectors.yaml`。
  - 實作路由器阻擋非 `dry_run` 下使用 `LocalMockStorage`；`finally` 強制執行暫存刪除並寫入 `media_staging_log`；遇登入/2FA/CAPTCHA 截圖轉 `PAUSED_AUTH_REQUIRED`。
- **驗證指令**：`pytest tests/integration/test_router.py -q`
- **預期結果**：Exit Code `0`，無論成功或例外皆清理暫存檔；Mock URL 正式發布被攔截回報 `MOCK_STORAGE_NOT_PUBLISHABLE`。

---

### Phase 4：排程器、CLI 與 Textual 4 視圖 TUI

#### `TASK-11`：排程服務、macOS `launchd` 設定與 CLI 入口
- **前置相依**：`TASK-10`
- **對應規格**：`FR-08`（`AC-31`–`AC-33`, `EC-43`–`EC-48`）、`NFR-08`
- **檔案清單**：`src/darui/scheduler/service.py`、`src/darui/scheduler/launchd.py`、`src/darui/cli.py`、`tests/integration/test_scheduler.py`
- **實作要點**：
  - 實作 `compute_staggered_schedule` 與 `worker run-due` 原子搶鎖執行（區分 Exit Code `0/1/2`）。
  - 產生兩份 macOS `launchd` plist 範本（`com.daruiupdater.worker.plist` 每 300 秒執行 `worker run-due`；`com.daruiupdater.token-refresh.plist` 每 30 天執行 `auth refresh-token`），不自動覆寫系統 `~/Library/LaunchAgents/` 除非使用者顯式執行 `darui launchd install`。
- **驗證指令**：`pytest tests/integration/test_scheduler.py -q`
- **預期結果**：Exit Code `0`，雙進程同時喚醒 `run-due` 時單一任務僅執行 1 次。

#### `TASK-12`：Textual 4 視圖 TUI 介面
- **前置相依**：`TASK-05`、`TASK-08`、`TASK-11`
- **對應規格**：`FR-10`（`AC-36`–`AC-38`, `EC-56`–`EC-62`）、`NFR-03`、`NFR-08`
- **檔案清單**：`src/darui/tui/app.py`、`src/darui/tui/styles.tcss`、`tests/integration/test_tui.py`
- **實作要點**：
  - 實作 4 個核心視圖（Inbox & Drafts、IG Search Modal `[S]`、Schedule Queue & History `[Q]`、Health & Auth `[H]`）。
  - 作品與角色欄綁定 300ms Debounce + `@work(exclusive=True)` 併發查詢 Wiki/Bangumi。
  - 按 `P` 前強制執行 `FR-02`–`FR-04` 驗證，任一阻擋錯誤即停於主畫面並禁止寫入 `approval_tokens`。
- **驗證指令**：`pytest tests/integration/test_tui.py -q`
- **預期結果**：Exit Code `0`，Textual Pilot 測試驗證 `AC-36`–`AC-38` 與視窗縮放保護。

---

## 3. 階段里程碑總覽

| 里程碑 | 涵蓋任務 | 交付驗收重點 |
| :--- | :--- | :--- |
| **M1：離線核心完成** | `TASK-01` ~ `TASK-05` | 掃描、脫敏 EXIF、Strict Schema、Jinja2、場次日曆校驗全數通過單元測試。 |
| **M2：資產與帳本完成** | `TASK-06` ~ `TASK-07` | Pillow 轉檔、`TempMediaStorage` Mock、SQLite `0600` 5 表與單次 Token 就緒。 |
| **M3：搜尋與雙軌完成** | `TASK-08` ~ `TASK-10` | IG 三層漏斗、Bangumi/Wiki 非同步搜尋、Graph API 與 CDP 補位路由器通過整合測試。 |
| **M4：排程與 TUI 上線** | `TASK-11` ~ `TASK-12` | `launchd` 排程 CLI 與 Textual 4 視圖可用，進入階段 2 人工審核閘門。 |

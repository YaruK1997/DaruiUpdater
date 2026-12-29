# 變更紀錄 (`docs/07_changelog.md`)

## `[v0.6.3]` — 2026-12-29

### 修復與優化 (Hotfix)
- **TUI 新增全域重新整理快捷鍵（`Ctrl+R` / `F5`）**：
  - `DaruiApp.BINDINGS` 新增 `ctrl+r`（Footer 顯示、`priority=True`）與 `f5`（隱藏別名、`priority=True`），避開既有 `r`（重試任務）衝突，於輸入框內亦可觸發。
  - 新增 `action_refresh_current_view()`：依當前視圖重掃 `media_inbox/`（保留原選取 `batch_id`）、重讀 SQLite Queue／History，或重整 Health 狀態；`HelpModal` 與 `README.md` 同步更新。
  - `refresh_batches()` 回傳掃描是否成功（`bool`），避免錯誤 banner 被成功訊息覆蓋。

---

## `[v0.6.2]` — 2026-12-29

### 新增功能與維運強化 (Ops Hardening)
- **2027 官方場次日曆補齊 (`config/events_calendar.yaml`)**：
  - 修正 `FF48` 為官方公告日期（`2027-02-19`–`2027-02-21`），並補齊已公告之 `CWT75`、`CWTK52`、`CWTT37`、`CWT76`、`PF46`。
- **Playwright Profile 鎖檔自癒 (`browser_adapter.py` / `ig_funnel.py`)**：
  - 新增 `heal_stale_browser_profile_locks()`：以無 shell 固定參數 `ps -ww -eo pid=,command=` 精確比對專用 `profile_dir`（含 macOS `/private` 正規化，絕不觸碰個人 Chrome）；僅於無存活 PID 時安全清除 `SingletonLock` / `SingletonSocket` / `SingletonCookie`（含損毀 symlink）。
- **IG UI Selector 唯讀巡檢 (`darui health check-selectors [--live]`)**：
  - 新增 `InstagramBrowserAdapter.check_selectors_readonly()` 與 CLI 子指令（0 寫入、0 點擊發文；Exit Code `0` 正常、`1` 漂移、`2` 需登入）。
  - TUI `[H]` Health 視圖新增「即時巡檢 Selectors」按鈕（`#btn-check-selectors-live`）。
- **TUI 批量錯開排程 (`[B]`)**：
  - 新增 `StaggeredScheduleModal` 與 `ScheduleConfirmModal` 預填支援：依 `compute_staggered_schedule()` 試算多批時間（優先同 `coser_handle`），逐批彈窗預填時間供人工核可，絕不跳過人工確認。

---

## `[v0.6.1]` — 2026-12-29（`main@aea0ff8` / `5907c48`）

### 修復與優化 (Hotfix)
- **`media_inbox/` 照片目錄最多支援四層目錄 (`5907c48`)**：
  - 將 `src/darui/core/inbox_scanner.py` 之硬編碼兩層迴圈重構為遞迴 `_walk_inbox_dir()`，新增常數 `MAX_SCAN_DEPTH = 4`（Depth `1..4`；Depth `>= 5` 列入 `depth_exceeded_ignored`）。
  - `merge_batch_fields(..., meta_layers=...)` 支援 `L1 < L2 < L3 < L4` 逐層淺層鍵覆蓋（向後相容既有參數）。
  - 擴充 `_extract_hints_from_folders()` 與 `_combine_folder_query_tokens()`，自動從多層父資料夾萃取 `event_code` / `day_num` 並濾除多層純數字年份與套組編號。
  - 新增 `test_v061_four_level_hierarchy_meta_inheritance_and_depth5_ignored` 單元測試，同步更新 `README.md`、`docs/01_spec.md`、`docs/06_execution_flow.md` 與 `docs/08_roadmap_and_plans.md`。

### 驗證結果 (Verification)
- `.venv/bin/pytest -q --tb=short`：**`224 passed`**
- `.venv/bin/python tools/run_stage4.py`：**`Exit 0`**（0 Secrets / 0 Critical-High-Medium）
- 實機掃描驗證：`media_inbox/test_L1/L2/L3/L4` 正確辨識至第 4 層（`empty_batches: ["test_L1/L2/L3/L4"]`）。

---

## `[v0.6.0]` — 2026-12-29（`da34fd0` / `8534316` / `c9790c5`）

### 架構重構 (Refactor)
- **取消官方 Graph API `v22.0` 與 R2/S3 雲端暫存，全面改採 Playwright 無頭瀏覽器 (`da34fd0`)**：
  - 新增 `src/darui/execution/browser_adapter.py`（`InstagramBrowserAdapter`：持久化設定檔 `.runtime/browser_profile/` `0o700`、`publish_post` / `schedule_native_post` / `interactive_login` / `check_session_health`）。
  - 新增 CLI 子指令 `darui browser login` 與 `darui browser status [--live]`；`confirm` 與 `worker run-due` 支援 `--headed` 除錯。
  - 刪除 `ig_graph_client.py`、`temp_storage.py`、`cdp_adapter.py` 及對應舊測試；SQLite 移除 `media_staging_log` 表；`launchd` 移除 `token-refresh` plist；CLI 移除 `darui auth` / `darui storage`。
  - `config/settings.example.yaml` 與 `src/darui/core/settings.py` 改為 `browser:` 與精簡 `execution.max_retries`（維持 `extra="forbid", strict=True`）。
  - IG 搜尋漏斗精簡為 2 層（L1 `known_handles` → L2 `PlaywrightIgBrowserBackend`：`browser_xhr` / `browser_dom`）；TUI `[H]` Health 視圖改顯示 Playwright 設定檔狀態、selectors 與 worker plist。
  - 淨刪 **6,289 行**程式碼，`src/` 舊模組／符號掃描 `CLEAN_SRC`（0 殘留）。

### 修復 (Fix)
- **Playwright macOS 雙執行檔 Cookie 隔離與 SPA 渲染等待 (`c9790c5`)**：
  - 所有 `launch_persistent_context(...)` 呼叫統一指定 `channel="chromium"`（`--headless=new`），解決 `chromium` 與 `chromium_headless_shell` 之間的 macOS Keychain Cookie 解密隔離問題。
  - 新增 `_has_session_cookie()`：`interactive_login()` 須確認取得非空 `sessionid` Cookie 才關閉視窗回傳成功。
  - `check_session_health(probe_live=True)` 新增最多 8 秒 SPA hydration 輪詢等待，並將 `'input[name="username"]'` 與 `'div[aria-label="Log In"]'` 納入 `_AUTH_DOM_SELECTORS`。

---

## `[v0.5.0]` — 2026-12-28（`Superseded @ e1739d7`）

- 曾實作純 Python AWS SigV4 `S3CompatibleStorage`、`darui auth init`、`darui storage cleanup-orphans` 與嚴格 `config/settings.yaml` Loader（當時 `288 passed`、Stage 4 `Exit 0`）。
- 依架構轉向決策已由 **`v0.6.0`** 完整取代並移除官方 API 與雲端暫存層，僅保留嚴格 `config/settings.yaml` Loader。

---

## `[v0.4.0+]` — 2026-12-28（`main@46692b4`）

### 新增功能 (Features)
- **TUI 與 CLI 原子核可入口 (`46692b4`)**：
  - 新增 TUI Queue 視圖 `[A]` 核可操作與 CLI 指令 `darui confirm <job_id> <confirm_token>`，透過 `BEGIN IMMEDIATE` 原子核銷一次性 `confirm_token`（Exit Code `0` 成功、`1` 失敗、`2` `PAUSED_AUTH_REQUIRED`）。
- **手動確認發佈時間 Modal (`63f4117`)**：
  - 排程 `stage` 進佇列前強制彈出「手動確認發佈時間」視窗（`[P]` 觸發），避免誤以預設時間直接寫入排程。

### 修復與體驗優化 (Hotfixes)
- **統一 `UTC+8` 時間顯示 (`2bd8675`)**：排程時間、發佈時間與 Token 到期時間統一改以 `UTC+8` 顯示。
- **顯式草稿存檔快捷鍵 (`7ab2200`)**：新增 `Ctrl+S` 快捷鍵顯式觸發批次草稿儲存。
- **表單即時自動存草稿 (`c51207d`)**：編輯表單欄位或選取搜尋建議後立即自動儲存批次草稿。
- **SQLite Schema 自動初始化 (`6d1a63b`)**：TUI、`stage_job` 與 `worker` 查詢前自動確保 SQLite Schema 已建立。

---

## `[v0.4.0]` — 2026-12-26

### 新增功能與核心架構 (Features & Architecture)
- **專案骨架與設定範本 (`TASK-01`, `a698020`)**：建立純確定性 `darui` 專案結構（零本地 LLM、零 `google-antigravity` 依賴）、`config/*.example.yaml` 與 `config/events_calendar.yaml`。
- **嚴格參數驗證與資安護欄 (`TASK-02`, `ee46a0a`)**：建立 Pydantic v2 `strict=True, extra="forbid"` 資料模型、統一 `DaruiError`、`DomainGuard`（精確 HTTPS 白名單）、`MediaGuard`（阻擋 `..`/逃逸 symlink/超量檔案）與 `SecretRedactionFilter`。
- **媒體掃描、EXIF 脫敏與轉檔 (`TASK-03`, `60a538e`；`TASK-06`, `60786c5`)**：實作 2 層唯讀掃描（`<= 20` 張）、強制剝離 `GPSInfo`、Pillow 轉白底 sRGB JPEG（`<= 8 MiB`）與 `TempMediaStorage` Protocol / `LocalMockStorage`（`dry_run` 用）。
- **文案範本引擎與場次校驗 (`TASK-04`, `dbc9098`；`TASK-05`, `041b787`)**：實作 Jinja2 Sandbox 文案渲染（`templates/ig_cosplay_event_v1.yaml`）、Hashtag 正規化去重，以及 `events_calendar.yaml` 與 EXIF 拍攝日誤差交叉驗證。
- **SQLite 儲存、原子核可與防重發帳本 (`TASK-07`, `1544fc0`)**：建立 `.runtime/darui.db`（`0o600`, WAL, FK=ON）、CSPRNG 32 bytes 單次 `confirm_token`（僅存 SHA-256、TTL `900s`）與 `publish_history`（含 `repost_seq`）。
- **複合搜尋引擎 (`TASK-08`, `65da90b`)**：實作 IG 3 層漏斗（L1 `known_handles.local.yaml` `0o600 + flock` → L2 Business Discovery 預設關閉 → L3 CDP XHR/DOM）及併發 Bangumi / Wikipedia / Moegirl（5s Fail-Soft、300ms Debounce）。
- **混合雙軌執行、排程與 TUI (`TASK-09`–`TASK-12`, `962fe17` / `140db92` / `94da820` / `8335022`)**：
  - 官方 Instagram Graph API `v22.0` 用戶端與 Token 續期（`darui auth refresh-token`）。
  - Chrome CDP `:9222` 補位軌（`config/ig_selectors.yaml`，預設關閉）與 `Hybrid Execution Router`（遇 HTTP `401` / Meta error `190` / 2FA / CAPTCHA 轉 `PAUSED_AUTH_REQUIRED`，禁降級／禁繞過）。
  - 排程服務（`darui worker run-due`）與 macOS `launchd` plist 安裝（worker `300s` / auth refresh `30d`）。
  - Textual 4 視圖全鍵盤 TUI（Inbox、`[S]` Search Modal、`[Q]` Queue/History、`[H]` Health & Auth）與 Pilot 測試。
- **容器化、健康探針與文件 (`Stage 5`, `88df38d`)**：建立非 root `Dockerfile`、`GET /healthz` 唯讀探針、`docs/06_execution_flow.md` 與 `README.md`。

### 驗證與品質指標 (Verification)
- **Stage 1 (`CP-1`, `29d52a6`)**：產生 `docs/00_task_dag.json` 並同步快取。
- **Stage 2 (`CP-2`, `21c2d22`)**：修復 W4 獨立審查發現 `S2-001`、`S2-002`、`S2-003`。
- **Stage 3B (`CP-3`, `f160ab2`)**：`pytest + cov` 全量覆蓋率 **`94%`**、10 大核心模組皆 `>= 95%`、`AC 39/39`、`EC 62/62`、`R1/R2/R3` 全數 `PASS`（0 Flaky、`Exit 0`）。
- **Stage 4 (`CP-4` / `CP-5`, `c911648`)**：確定性資安閘門 `Exit 0`（0 Secrets、0 Critical/High/Medium、`.security-allowlist.yml` 維持 `[]`）。

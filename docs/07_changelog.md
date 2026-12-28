# 變更紀錄 (`docs/07_changelog.md`)

## `[Unreleased]` — 2026-12-28（`main@46692b4`）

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

# DaruiUpdater

確定性 CLI / TUI Cosplay 活動 Instagram 發文與排程工具（`v0.4.0`）。

- **零本地 LLM / 零 `google-antigravity` 依賴**：所有掃描、驗證、文案渲染、轉檔與排程流程皆為確定性邏輯。
- **原圖唯讀與隱私保護**：`media_inbox/` 嚴格唯讀，EXIF 讀取與轉檔皆強制剝離 `GPSInfo` 與經緯度欄位。
- **兩階段人工核可**：所有發文與排程須先通過 `FR-02`–`FR-04` 校驗，經一次性 `confirm_token`（CSPRNG 32 bytes、僅存 SHA-256、TTL 900s）核銷後才會進入執行軌。
- **混合雙軌執行**：以官方 Instagram Graph API `v22.0` 為主軌，Chrome CDP `:9222` 補位軌與選配 L2 Business Discovery 預設皆關閉。

---

## 系統架構

```text
media_inbox/ (唯讀，最多 2 層)
    │
    ▼
inbox_scanner + exif_reader (GPS 脫敏 / 4 層欄位合併 / <= 20 張)
    │
    ├──► CompositeSearchProvider
    │       ├─ IG 3 層漏斗: L1 known_handles(0600+flock) -> L2 Business Discovery(選配) -> L3 CDP XHR/DOM
    │       └─ 外部併發: Bangumi + Wikipedia + Moegirl (5s Fail-Soft / 300ms Debounce)
    ▼
schemas (Pydantic v2 strict=True) + templates (Jinja2 Sandbox) + verifier (events_calendar.yaml)
    │
    ▼  (通過 FR-02~04)
stage_job -> SQLite .runtime/darui.db (0600, WAL, FK=ON) -> PENDING_APPROVAL + approval_token
    │
    ▼  (confirm_job: BEGIN IMMEDIATE 原子核銷)
    ├─ dry_run=True  ──► media_prep + TempMediaStorage 模擬 ──► DRY_RUN_DONE (不寫入 publish_history)
    ├─ ig_native     ──► CDP Adapter (嚴格檢查 schedule_button) ──► SCHEDULED_ON_IG
    └─ local_queue   ──► SCHEDULED ──► launchd (300s) / darui worker run-due 原子搶鎖
                                              │
                                              ▼
                              media_prep (白底 sRGB JPEG <= 8 MiB)
                                              │
                                              ▼
                              Hybrid Execution Router
                                ├─ 主軌: Graph API v22.0 (Bearer Header)
                                ├─ 補位: Chrome CDP :9222 (config/ig_selectors.yaml)
                                ├─ 遇 401/190/2FA/CAPTCHA -> PAUSED_AUTH_REQUIRED (禁降級/禁繞過)
                                └─ finally: 刪除暫存物件並清空 .runtime/prepared/<job_id>/
```

---

## 環境需求與快速開始

- Python `>= 3.11`（建議使用 `uv` 搭配 Python 3.12）
- 選配：Docker（容器化健康探針）、Google Chrome（僅在開啟 CDP `:9222` 補位或 `ig_native` 排程時需要）

```bash
# 1. 建立虛擬環境並安裝專案與開發依賴
uv venv --python python3.12 .venv
uv pip install --python .venv/bin/python -e ".[dev]"

# 2. 複製範例設定檔（實際設定檔已列入 .gitignore）
cp config/settings.example.yaml config/settings.yaml
cp config/known_handles.yaml.example config/known_handles.local.yaml

# 3. 掃描收件匣確認設定正常
.venv/bin/darui scan
```

---

## CLI 指令總覽

| 指令 | 說明 |
| :--- | :--- |
| `darui scan` | 唯讀掃描 `media_inbox/`（最多 2 層）、讀取脫敏 EXIF、合併欄位並輸出 JSON 報告。 |
| `darui verify <batch_id>` | 對指定批次執行 `FR-02`（Schema）、`FR-03`（Jinja2 文案）與 `FR-04`（場次日曆與 EXIF 誤差）校驗。 |
| `darui confirm <job_id> <confirm_token>` | 以 `BEGIN IMMEDIATE` 原子核銷一次性 `confirm_token`，依任務模式轉為 `SCHEDULED` / `DRY_RUN_DONE` / `SCHEDULED_ON_IG` 並輸出 JSON（Exit Code：`0` 成功、`1` 失敗、`2` `PAUSED_AUTH_REQUIRED`；支援 `--db-path` / `--runtime-dir` / `--inbox-dir` / `--templates-dir` / `--token-path` / `--allow-cdp-fallback`）。 |
| `darui tui` | 啟動 Textual 4 視圖全鍵盤終端機介面。 |
| `darui worker run-due` | 回收逾時崩潰的 `ig_native` 任務，並以 `BEGIN IMMEDIATE` 原子搶鎖執行到期 `local_queue` 任務（Exit Code 優先序 `2 > 1 > 0`）。 |
| `darui storage cleanup-orphans [--older-than-minutes 30]` | 掃描 `media_staging_log` 中未清理且逾時的孤兒暫存物件，逐筆呼叫 `storage.delete()` 並回寫 `deleted_at_utc` / `cleanup_error`。 |
| `darui auth init --ig-user-id <ID> --token-stdin [--verify]` | 以 `0o600` + `flock` + `os.replace` 原子初始化 `.runtime/ig_api_token.json`（不印出明文；`--verify` 呼叫 Graph API `GET /me` 驗證）。 |
| `darui auth refresh-token [--force]` | 續期 Instagram 長效 Token（預設剩餘效期 `<= 30` 天才續期，原子寫入並維持 `0o600`）。 |
| `darui launchd install` | 顯式安裝 macOS `launchd` plist（`worker run-due` 每 300 秒、`auth refresh-token` 每 30 天）。 |
| `darui health-serve --host 127.0.0.1 --port 8080` | 啟動唯讀 HTTP 健康探針服務，提供 `GET /healthz`。 |

---

## 正式雲端暫存設定與實機驗收（`v0.5.0`）

1. **設定 R2 / S3 環境變數（禁明文寫入 `config/settings.yaml`）**
   ```bash
   export DARUI_S3_ACCESS_KEY_ID="<ACCESS_KEY_ID>"
   export DARUI_S3_SECRET_ACCESS_KEY="<SECRET_ACCESS_KEY>"
   ```
2. **更新 `config/settings.yaml`（`extra="forbid"`，僅放非機密欄位）**
   ```yaml
   storage:
     endpoint_url: "https://<ACCOUNT_ID>.r2.cloudflarestorage.com"
     bucket: "darui-temp"
     region: "auto"
     public_base_url: null   # 或填入公開 CDN 網域
     presign_ttl_seconds: 900
   execution:
     storage_backend: "r2"   # "local_mock" | "r2" | "s3"
     allow_cdp_fallback: false
   ```
3. **初始化並驗證 IG 長效 Token**
   ```bash
   printf '%s' "$IG_LONG_LIVED_TOKEN" | .venv/bin/darui auth init \
     --ig-user-id "<IG_USER_ID>" --token-stdin --expires-in-days 60 --verify
   ```
4. **TUI `[H]` 檢查與 1 筆實機發佈驗收**
   - 啟動 `.venv/bin/darui tui`，按 `[H]` 確認 `TempMediaStorage` 顯示 `s3_compatible [OK] (可發布)`。
   - 依序跑 1 筆單圖與 1 筆多圖輪播（含 `collaborator` / `user_tags`），核對 IG 貼文與 `ig_permalink`。
5. **確認雲端暫存零殘留**
   ```bash
   .venv/bin/darui storage cleanup-orphans --older-than-minutes 30
   ```
   - 預期 `scanned: 0, deleted: 0, failed: 0`，且 `.runtime/prepared/` 無殘留目錄。

---

## Textual TUI 4 視圖與快捷鍵

執行 `.venv/bin/darui tui` 後可使用以下視圖與按鍵：

| 視圖 / 按鍵 | 功能說明 |
| :--- | :--- |
| **Inbox & Drafts（主畫面）** | 左欄批次清單（`[x]` 已發、`[!]` 阻擋/缺欄、`[~]` >10 張黃燈）；右欄即時 Pydantic 校驗表單與 300ms Debounce Wiki/Bangumi 建議；底部 Jinja2 即時預覽。 |
| **`[S]` IG Search Modal** | 複合搜尋 IG Handle，顯示來源標籤（`local_memory` / `official_api` / `cdp_xhr` / `cdp_dom`）與分數；`Enter` 回填無 `@` 之 handle 並可記憶至 `known_handles.local.yaml`。 |
| **`[Q]` Schedule Queue & History** | 檢視 `schedule_jobs`（含 `SCHEDULED_ON_IG`）與 `publish_history`（含 `repost_seq`），支援 `[A]` 核可（輸入一次性 token）、`[C]` 取消與 `[R]` 人工重試（轉 `PENDING_APPROVAL`）。 |
| **`[H]` Health & Auth** | 顯示 Token 剩餘天數（絕不顯示 API Token 明文）、L2 Business Discovery 狀態、`TempMediaStorage`、CDP `:9222`、`ig_selectors.yaml` 探測燈號與 `launchd` plist 狀態。 |
| **`[E]` / `[Ctrl+S]` / `[V]` / `[P]` / `[A]` / `[?]`** | `[E]` 編輯當前批次、`[Ctrl+S]` 儲存草稿、`[V]` 手動重跑 `FR-02`–`FR-04` 校驗、`[P]` 開啟排程確認視窗（可勾選 `Dry-Run`）並 `stage` 產生一次性 Token（可選擇「立即核可」或「稍後核可」）、`[A]` Queue 視圖核可選取的 `PENDING_APPROVAL` 任務、`[?]` 快捷鍵說明。 |

> 終端機視窗小於 `80×24` 時會自動顯示最小尺寸保護提示。

---

## 安全設計與預設防護

- **最小檔案權限（`0o600`）**：SQLite `.runtime/darui.db`、`.runtime/ig_api_token.json`、`config/known_handles.local.yaml` 與草稿檔皆收緊至 `0o600`；併發寫入採 `fcntl.flock` + 臨時檔原子置換。
- **網域與媒體護欄（`guards.py`）**：`DomainGuard` 強制精確 HTTPS 白名單（禁 `http://` 與內嵌帳密，`mock.local.invalid` 僅限 `dry_run=True`）；`MediaGuard` 阻擋 `..`、逃逸 symlink、非靜態圖副檔名與超過 100 MB 之檔案。
- **敏感資訊遮蔽**：`SecretRedactionFilter` 同步遮蔽 HTTP Header `Authorization: Bearer ...` 與 Query Param `access_token=`；`CLI` 錯誤輸出亦先經過濾。
- **安全預設值**：`config/settings.example.yaml` 預設 `search.enable_business_discovery: false` 與 `execution.allow_cdp_fallback: false`。
- **嚴禁繞過驗證**：Graph API 回傳 HTTP `401` / Meta error `190`，或 CDP 偵測到登入、2FA、CAPTCHA 時，立即中止並轉為 `PAUSED_AUTH_REQUIRED`（CDP 同時截圖留存於 `.runtime/screenshots/`）。

---

## Docker 容器化與健康探針

[Dockerfile](file:///Users/yaru/Desktop/side-project/DaruiUpdater/Dockerfile) 採用 `python:3.12-slim` 與非 root 使用者 `darui`：

```bash
# 建置映像
docker build -t darui-updater:0.4.0 .

# 啟動容器（僅綁定本機）
docker run -d --name darui-updater -p 127.0.0.1:8080:8080 darui-updater:0.4.0

# 檢查健康探針（預期 HTTP 200 OK）
curl -i http://127.0.0.1:8080/healthz
# {"status": "ok", "service": "darui-updater", "version": "0.4.0"}
```

---

## 測試與確定性閘門

```bash
# 執行單元與整合測試（含覆蓋率）
.venv/bin/python -m pytest -q --cov=src/darui --cov-report=term-missing tests

# Stage 3B 多輪測試與獨立審查閘門（R1 + R2 + R3 雙跑防抖）
.venv/bin/python tools/run_stage3b.py --round all

# Stage 4 資訊安全阻擋性閘門（0 Secrets / 0 Critical-High-Medium）
.venv/bin/python tools/run_stage4.py
```

目前驗證結果（`v0.4.0`）：
- 全量覆蓋率 **94%**、10 大核心模組皆 ≥ **95%**、`AC` **39/39** 與 `EC` **62/62** 對應率 **100%**
- Stage 3B：`Exit 0`（`R1 / R2 / R3` 全數 `PASS`、0 Flaky、0 阻擋缺陷）
- Stage 4：`Exit 0`（0 Secrets、0 Critical/High/Medium、`.security-allowlist.yml` 維持空白 `[]`）

---

## 目錄結構與文件索引

```text
DaruiUpdater/
├── config/                    # events_calendar.yaml / ig_selectors.yaml / *.example.yaml
├── templates/                 # ig_cosplay_event_v1.yaml (Jinja2 範本)
├── src/darui/
│   ├── core/                  # schemas / guards / exif_reader / inbox_scanner / templates / verifier / media_prep
│   ├── storage/               # db / approvals / history / temp_storage / known_handles
│   ├── providers/             # base / ig_funnel / external_wiki / composite
│   ├── execution/             # ig_graph_client / cdp_adapter / router
│   ├── scheduler/             # service / launchd
│   ├── tui/                   # app.py / styles.tcss (Textual 4 視圖)
│   ├── cli.py                 # darui CLI 入口
│   └── health.py              # GET /healthz 探針服務
├── tests/                     # unit/ 與 integration/
├── tools/                     # router.py / run_stage3b.py / run_stage4.py / defect_logger.py
├── Dockerfile                 # 非 root USER darui 健康探針映像
└── docs/                      # 規格、計畫、測試、資安與流程文件
```

| 文件 | 說明 |
| :--- | :--- |
| [docs/01_spec.md](file:///Users/yaru/Desktop/side-project/DaruiUpdater/docs/01_spec.md) | 系統規格、FR/AC/NFR、EC 邊界情境與資料契約 |
| [docs/01_plan.md](file:///Users/yaru/Desktop/side-project/DaruiUpdater/docs/01_plan.md) | 分階段實作計畫（`TASK-01`–`TASK-12`） |
| [docs/03_test_plan.md](file:///Users/yaru/Desktop/side-project/DaruiUpdater/docs/03_test_plan.md) | 測試計畫與 `AC`/`EC` 追溯矩陣 |
| [docs/04_test_report.md](file:///Users/yaru/Desktop/side-project/DaruiUpdater/docs/04_test_report.md) | Stage 3B 多輪測試閘門報告 |
| [docs/05_security_audit.md](file:///Users/yaru/Desktop/side-project/DaruiUpdater/docs/05_security_audit.md) | Stage 4 資訊安全稽核報告 |
| [docs/06_execution_flow.md](file:///Users/yaru/Desktop/side-project/DaruiUpdater/docs/06_execution_flow.md) | 實際執行流程圖（ASCII + Mermaid） |

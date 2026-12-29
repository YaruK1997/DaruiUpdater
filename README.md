# DaruiUpdater

Cosplay 攝影活動的本機確定性 Instagram 發文工具（CLI + Textual TUI + Playwright 無頭瀏覽器）。

## 核心架構（`v0.6.1`）

已移除官方 Graph API 與 R2/S3 雲端暫存依賴，全面改以 **Playwright 持久化設定檔無頭瀏覽器**直接操作 Instagram Web：

- **無頭執行**：首次透過 `darui browser login` 開啟有頭瀏覽器手動登入並保存 session 至 `.runtime/browser_profile/`（`0o700`），後續發布、原生排程與 IG 搜尋皆在 `headless: true` 下執行。
- **人工雙階段核可（FR-07）**：`stage_job`（產生一次性 `confirm_token`）→ `confirm_job`（`BEGIN IMMEDIATE` 原子核銷）。
- **外部選擇器**：所有 Instagram Web DOM selector 集中於 [config/ig_selectors.yaml](file:///Users/yaru/Desktop/side-project/DaruiUpdater/config/ig_selectors.yaml)（支援 EN / ZH-TW / JA）。
- **安全護欄**：遇登入頁、2FA、停權或 CAPTCHA 立即截圖存至 `.runtime/screenshots/` 並標記 `PAUSED_AUTH_REQUIRED`，絕不繞過驗證。

```text
  media_inbox/ (唯讀) ──► inbox_scanner + exif_reader (去 GPS)
                                 │
                                 ▼
  CLI / Textual TUI ◄──► schemas (strict) + templates (Sandbox) + verifier
        │                        │
        ▼ (人工核可 FR-07)       ▼ (2 層 IG 搜尋 + Bangumi/Wiki)
  stage_job → confirm_job ──► SQLite .runtime/darui.db (0o600)
                                 │
                                 ▼
  media_prep (sRGB JPEG <= 8 MiB) ──► InstagramBrowserAdapter (headless=true)
                                        ├─ 成功 → publish_history
                                        ├─ 驗證 → 截圖存 .runtime/screenshots/
                                        │          → PAUSED_AUTH_REQUIRED
                                        └─ finally → 清空 .runtime/prepared/<job_id>/
```

---

## 快速安裝與設定

```bash
# 1. 安裝套件與開發依賴
uv pip install --python .venv/bin/python -e ".[dev]"
.venv/bin/playwright install chromium

# 2. 複製範例設定檔（實際設定檔已列入 .gitignore）
cp config/settings.example.yaml config/settings.yaml
cp config/known_handles.yaml.example config/known_handles.local.yaml

# 3. 首次有頭登入並保存 session
.venv/bin/darui browser login

# 4. 確認無頭瀏覽器登入態與收件匣掃描
.venv/bin/darui browser status --live
.venv/bin/darui scan
```

---

## CLI 指令總覽

| 指令 | 說明 |
| :--- | :--- |
| `darui scan` | 唯讀掃描 `media_inbox/`（最多 4 層）、讀取脫敏 EXIF、合併欄位並輸出 JSON 報告。 |
| `darui verify <batch_id>` | 對指定批次執行 `FR-02`（Schema）、`FR-03`（Jinja2 文案）與 `FR-04`（場次日曆與 EXIF 誤差）校驗。 |
| `darui browser login` | 開啟有頭瀏覽器手動登入 Instagram，將持久化 session 保存至 `.runtime/browser_profile/`（`0o700`）。 |
| `darui browser status [--live]` | 檢查瀏覽器設定檔是否存在；加 `--live` 會以無頭模式實測登入態。 |
| `darui health check-selectors [--live]` | 唯讀巡檢 `config/ig_selectors.yaml`（0 寫入、0 點擊發文；Exit Code `0` 正常、`1` 漂移、`2` 需登入）。 |
| `darui confirm <job_id> <confirm_token> [--headed]` | 原子核銷一次性 `confirm_token`，依任務模式轉為 `SCHEDULED` / `DRY_RUN_DONE` / `SCHEDULED_ON_IG`（Exit Code：`0` 成功、`1` 失敗、`2` `PAUSED_AUTH_REQUIRED`）。 |
| `darui worker run-due [--headed]` | 回收逾時崩潰的 `ig_native` 任務，並以 `BEGIN IMMEDIATE` 原子搶鎖執行到期 `local_queue` 任務（Exit Code 優先序 `2 > 1 > 0`）。 |
| `darui tui [--settings PATH]` | 啟動 Textual 4 視圖全鍵盤終端機介面。 |
| `darui launchd install` | 顯式安裝 macOS `launchd` Worker plist（`worker run-due` 每 300 秒）。 |
| `darui health-serve --host 127.0.0.1 --port 8080` | 啟動唯讀 HTTP 健康探針服務，提供 `GET /healthz`。 |

---

## Textual TUI 4 視圖與快捷鍵

執行 `.venv/bin/darui tui` 後可使用以下視圖與按鍵：

| 視圖 / 按鍵 | 功能說明 |
| :--- | :--- |
| **Inbox & Drafts（主畫面）** | 左欄批次清單（`[x]` 已發、`[!]` 阻擋/缺欄、`[~]` >10 張黃燈）；右欄即時 Pydantic 校驗表單與 300ms Debounce Wiki/Bangumi 建議；底部 Jinja2 即時預覽。 |
| **`[S]` IG Search Modal** | 2 層漏斗搜尋 IG Handle（`local_memory` → Playwright `browser_xhr` / `browser_dom`），`Enter` 回填無 `@` 之 handle 並可記憶至 `known_handles.local.yaml`。 |
| **`[Q]` Schedule Queue & History** | 檢視 `schedule_jobs` 與 `publish_history`（含 `repost_seq`），支援 `[A]` 核可、`[C]` 取消與 `[R]` 人工重試。 |
| **`[H]` Health** | 顯示 Playwright 無頭瀏覽器設定檔狀態、`config/ig_selectors.yaml` 探測燈號（含「即時巡檢 Selectors」按鈕）與 `launchd` Worker plist 狀態。 |
| **`[E]` / `[Ctrl+S]` / `[Ctrl+R]` / `[V]` / `[P]` / `[B]` / `[A]` / `[?]`** | `[E]` 編輯、`[Ctrl+S]` 儲存草稿、`[Ctrl+R]`（或 `[F5]`）重新整理當前視圖、`[V]` 手動重跑校驗、`[P]` 單筆排程確認、`[B]` 批量錯開排程試算（逐批預填人工確認）、`[A]` Queue 核可、`[?]` 說明。 |

---

## 安全設計

- **最小權限**：SQLite `.runtime/darui.db`、`config/known_handles.local.yaml` 與草稿檔維持 `0o600`；瀏覽器設定檔 `.runtime/browser_profile/` 維持 `0o700`。
- **嚴格設定驗證**：`config/settings.yaml` Loader 使用 Pydantic v2 `ConfigDict(extra="forbid", strict=True)`。
- **網域與媒體護欄**：`DomainGuard` 強制 HTTPS 白名單（僅保留 `www.instagram.com`、`i.instagram.com` 與 Wiki/Bangumi）；`MediaGuard` 阻擋 `..`、逃逸 symlink 與非靜態圖。
- **嚴禁繞過驗證**：偵測到登入、2FA 或 CAPTCHA 時立即截圖停於 `PAUSED_AUTH_REQUIRED`。

---

## 測試與安全閘門

```bash
# 執行全量單元與整合測試
.venv/bin/pytest -q --tb=short

# Stage 4 資訊安全阻擋性閘門（0 Secrets / 0 Critical-High-Medium）
.venv/bin/python tools/run_stage4.py
```

目前驗證結果（`v0.6.1`・`main@aea0ff8`）：
- 全量測試：**`224 passed`**
- Stage 4 資安閘門：**`Exit 0`**（0 Secrets / 0 Critical-High-Medium）
- 舊模組／符號掃描（`src/`）：**`0 殘留`**（`v0.6.0` 淨刪 6,289 行）
- 實機驗證：`darui browser login / status --live` 通過、`media_inbox/` 4 層目錄掃描通過（`test_L1/L2/L3/L4`）

---

## 目錄結構

```text
DaruiUpdater/
├── config/                    # events_calendar.yaml / ig_selectors.yaml / settings.example.yaml
├── templates/                 # ig_cosplay_event_v1.yaml (Jinja2 範本)
├── src/darui/
│   ├── core/                  # schemas / settings / guards / exif_reader / media_prep / templates / verifier
│   ├── providers/             # base / composite / external_wiki / ig_funnel (L1 + headless L2)
│   ├── execution/             # browser_adapter (Playwright) / router
│   ├── scheduler/             # service (worker run-due) / launchd (worker plist)
│   ├── storage/               # db / approvals / history / known_handles
│   ├── tui/                   # app.py / styles.tcss (4 視圖)
│   ├── cli.py                 # darui CLI 入口
│   └── health.py              # GET /healthz 探針服務
├── tests/                     # unit/ 與 integration/
└── docs/                      # 規格、執行流程、變更紀錄與路線圖
```

---

## 文件索引

| 文件 | 說明 |
| :--- | :--- |
| [docs/01_spec.md](file:///Users/yaru/Desktop/side-project/DaruiUpdater/docs/01_spec.md) | 系統規格、FR/AC/NFR、EC 邊界情境與資料契約 |
| [docs/06_execution_flow.md](file:///Users/yaru/Desktop/side-project/DaruiUpdater/docs/06_execution_flow.md) | 實際執行流程圖（`v0.6.0` 無頭瀏覽器版） |
| [docs/07_changelog.md](file:///Users/yaru/Desktop/side-project/DaruiUpdater/docs/07_changelog.md) | 版本變更紀錄 |
| [docs/08_roadmap_and_plans.md](file:///Users/yaru/Desktop/side-project/DaruiUpdater/docs/08_roadmap_and_plans.md) | 路線圖與待辦計畫 |

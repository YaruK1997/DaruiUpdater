# 專案版本路線圖與規劃基準 (`docs/08_roadmap_and_plans.md`)

> **Single Source of Truth（規劃單一來源）**：本文件彙整 `DaruiUpdater` 後續所有版本之功能規劃、Hotfix 與已完成基準。**所有新增或修訂之版本計畫皆直接寫入本文件（最新版本置頂）**，`docs/00_task_dag.json` 仍專供 `tools/router.py` 執行期讀寫。
>
> **跨專案整併備註**：已承接舊版 `local-agent-up` 遺留價值項目（`v0.7.3`、`v0.9.0`、`v0.10.0`），並明確放棄所有本地模型相關項目（`llama.cpp` / Gemma 4 E4B / `gemini_bridge` / `v0.7.5` Thinking 熱切換 / `v0.8.0` 視覺選圖）。

---

## 版本狀態總覽

| 版本 | 優先序 | 規劃主題 | 預估工時 | 狀態 | 備註 / 承接來源 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **`v0.8.0`** | `P3` | 選配 `chrome-devtools-mcp` 開發／改版排錯伴生 & Reels / Threads 擴充評估 | 1–2 天 | `ROADMAP` | 承接原 `local-agent-up v0.10.0` |
| **`v0.7.0`** | `P2` | 作品／角色標籤組記憶庫（`hashtag_presets.local.yaml`）與 TUI 原圖預覽／首圖排序 | 1–1.5 天 | `ROADMAP` | 承接原 `local-agent-up v0.9.0` |
| **`v0.6.0`** | `P1` | 維運穩定度強化：2027 全年場次日曆、Chrome 孤兒 PID 自癒、Selector 巡檢與批量錯開排程 | 1–1.5 天 | `ROADMAP` | 承接原 `local-agent-up v0.7.3` |
| **`v0.5.0`** | `P0` | Production 上線必備：R2 / S3 正式 `TempMediaStorage`、`darui auth login` 初始化閉環、Graph API `v22.0` 實機驗收 | 1.5–2 天 | `ROADMAP` | 補齊現有 `LocalMockStorage` 缺口 |
| **`v0.4.0+`** | — | 零本地 LLM 確定性 CLI / Textual 4 視圖 TUI / 混合雙軌執行 / SQLite 原子核可 | — | **`COMPLETED`** | 基準點 `main@46692b4`（覆蓋率 `94%`、Stage 3B/4 `Exit 0`） |

```text
  [v0.4.0+ COMPLETED] ──► [v0.5.0 P0] ──► [v0.6.0 P1] ──► [v0.7.0 P2] ──► [v0.8.0 P3]
   確定性核心/TUI/閘門     R2/S3 雲端圖床   2027 場次日曆    標籤組記憶庫     DevTools 排錯
   main@46692b4 (94%)     OAuth 初始化     PID 自癒+巡檢    原圖 QuickLook   Reels / Threads
                          API 實機驗收     批量錯開排程     草稿首圖排序     架構評估
```

---

## `[v0.8.0]` 選配 `chrome-devtools-mcp` 排錯伴生 & 多媒體／平台擴充評估（P3・Roadmap｜預估 1–2 天）

> 承接原 `local-agent-up v0.10.0`。僅於 IG 前端改版排錯或 CDP 除錯時按需啟用，**絕不介入日常發佈流程**。

- **選配 `chrome-devtools-mcp` 開發／改版排錯 Runbook**：
  - 共掛專用 `http://127.0.0.1:9222`（強制啟用 `--no-usage-statistics --no-performance-crux`，選配 `--slim`）。
  - **資安紅線**：嚴禁 `--autoConnect` 誤掛個人日常 Chrome；`evaluate_script` 須經人工核准。
  - 產出改版排錯 Runbook，快速定位 `config/ig_selectors.yaml` 的 EN / ZH-TW / JA 漂移。
- **多媒體與雙平台擴充評估**：
  - 評估 Reels 影片（`.mp4` / `.mov`）之 Graph API `v22.0` 容器建立、轉碼輪詢與 `TempMediaStorage` 大小限制。
  - 評估 Threads API 雙平台共發之 Adapter 抽象邊界與文案範本相容性。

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

## `[v0.6.0]` 維運穩定度強化：2027 場次日曆、Chrome 孤兒 PID 自癒、Selector 巡檢與批量錯開排程（P1・Roadmap｜預估 1–1.5 天）

> 承接原 `local-agent-up v0.7.3`，優先補齊日常長期維運與防漂移能力。

- **補齊 2027 全年台灣場次日曆（`config/events_calendar.yaml`）**：
  - 2027 目前僅收錄 `FF48`；補齊 CWT / CWT-T / CWT-K / PF / CCF 2027 已知場次，維持既有 `days: {1: "YYYY-MM-DD"}` schema 與 `exif_max_day_diff: 1` 驗證。
- **Chrome `:9222` 孤兒 PID 偵測自癒**：
  - 僅比對專用 `--user-data-dir=<REPO_ROOT>/chrome-profile`（`ps -ww` + macOS `/private/*` 正規化，**絕不觸碰個人 Chrome**）。
  - 當 `:9222` 已回應但 PID 檔遺失／過期時自動同步回寫；啟動前遇無效 PID 之 `Singleton*` 鎖檔則安全清理。
- **IG UI Selector 唯讀巡檢（`darui health check-selectors`）**：
  - 唯讀檢測 `config/ig_selectors.yaml` 在 EN / ZH-TW / JA 語系下的關鍵側欄與 Modal selector（**0 寫入、0 點擊發文**）。
  - 結果同步顯示於 TUI `[H]` Health & Auth 視圖（含漂移警告燈號）。
- **TUI 批量錯開排程**：
  - 對同 Coser 多批次提供起始時間＋等距小時數試算，逐批帶入既有手動確認發佈時間彈窗（不跳過人工核可）。
- **預計觸及檔案**：
  - `config/events_calendar.yaml`
  - `src/darui/execution/cdp_adapter.py`
  - `src/darui/cli.py`
  - `src/darui/tui/app.py`
  - 對應單元／整合測試

---

## `[v0.5.0]` Production 上線必備：R2 / S3 正式 `TempMediaStorage`、`darui auth login` 與 Graph API `v22.0` 實機驗收（P0・Roadmap｜預估 1.5–2 天）

> 補齊目前從「`dry_run` 驗證完成」邁向「真實環境發佈」的最後一哩缺口。

```text
  media_prep (白底 sRGB JPEG <= 8 MiB)
        │
        ▼
  R2 / S3 TempMediaStorage (upload -> 短期簽章 / 公開 URL)
        │  (DomainGuard HTTPS 白名單驗證)
        ▼
  Graph API v22.0 (單圖 / 輪播 / collaborators / user_tags)
        │
        ▼ (finally 強制執行，無論成敗)
  delete(object_key) + 清理 .runtime/prepared/<job_id>/
  (失敗物件寫入孤兒清理紀錄，供下次 worker run-due 重試)
```

- **正式雲端 `TempMediaStorage`（Cloudflare R2 / S3 相容）**：
  - 擴充 `src/darui/storage/temp_storage.py`，新增支援 `storage_backend: "r2"` / `"s3"` 的正式實作（目前僅有 `LocalMockStorage`）。
  - 短期公開／簽章 URL 須對齊 `DomainGuard` 精確 HTTPS 白名單；`finally` 強制呼叫 `delete(object_key)`，刪除失敗記錄孤兒鍵並於下次 `worker run-due` 補清。
  - 串接 `health_check()` 至 TUI `[H]` Health & Auth 視圖顯示實際連線與可發佈燈號。
- **OAuth / Token 初始化閉環**：
  - 新增 `darui auth login`（或安全互動式匯入＋即刻呼叫 API 驗證有效性），以 `0o600` 原子寫入 `.runtime/ig_api_token.json`。
  - 完整銜接既有 `darui auth refresh-token` 與 `launchd` 30 天自動續期；全流程維持 `SecretRedactionFilter` 零明文輸出。
- **Graph API `v22.0` 實機端到端驗收**：
  - 使用真實 Professional Account（Business / Creator）驗證單圖、輪播、協作者邀請與 `user_tags`（`x, y ∈ [0.0, 1.0]`）座標標記。
  - 確認 `finally` 清除雲端暫存物件無殘留、`.runtime/prepared/<job_id>/` 已清空、且 `publish_history` 正確記錄指紋與 `repost_seq`。
- **預計觸及檔案**：
  - `src/darui/storage/temp_storage.py`
  - `config/settings.example.yaml`
  - `src/darui/cli.py`
  - `src/darui/tui/app.py`
  - `tests/unit/test_temp_storage.py`

---

## `[v0.4.0+]` 零本地 LLM 確定性 CLI / TUI 基準（Completed @ `main@46692b4`）

- **核心與安全基準（`v0.4.0`）**：
  - Pydantic v2 `strict=True, extra="forbid"`、Jinja2 Sandbox 文案範本、`events_calendar.yaml` 與 EXIF 誤差驗證、GPS 脫敏與白底 sRGB JPEG `<= 8 MiB` 轉檔。
  - `CompositeSearchProvider`：IG 3 層漏斗（L1 `known_handles.local.yaml` `0o600+flock` → L2 Business Discovery 預設關閉 → L3 CDP XHR/DOM）＋併發 Bangumi / Wikipedia / Moegirl（5s Fail-Soft、300ms Debounce）。
  - SQLite `.runtime/darui.db`（`0o600`, WAL, FK=ON）、兩階段一次性 `confirm_token`（32B CSPRNG / SHA-256 / TTL `900s`）、`BEGIN IMMEDIATE` 原子核銷與搶鎖、Graph API `v22.0` 主軌 + CDP `:9222` 補位預設關閉、`launchd` 排程與 Docker 非 root `/healthz` 探針。
  - 閘門驗證：全量覆蓋率 **`94%`**、10 大核心模組 `>= 95%`、`AC 39/39`、`EC 62/62`、Stage 3B `Exit 0`、Stage 4 `Exit 0`（0 Secrets / 0 Critical-High-Medium）。
- **`v0.4.0` 後最新 `main` 強化（`6d1a63b` → `46692b4`）**：
  1. SQLite Schema 自動初始化（TUI、`stage_job`、`worker` 查詢前確保建表）。
  2. 表單編輯與選擇建議即時存草稿，並支援 `Ctrl+S` 顯式存檔。
  3. 排程、發佈與 Token 到期時間統一以 `UTC+8` 顯示。
  4. `stage` 進佇列前強制彈出「手動確認發佈時間」視窗（`[P]`）。
  5. 補齊 TUI `[A]` 與 CLI `darui confirm <job_id> <confirm_token>` 原子核可入口。

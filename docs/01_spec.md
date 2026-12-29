# DaruiUpdater 系統規格書（Stage 1）

> **文件版本**：`v0.4.0-draft`  
> **建立日期**：2026-12-25  
> **專案路徑**：`/Users/yaru/Desktop/side-project/DaruiUpdater`  
> **上游依據**：`docs/ref/ig-automation-core-feature-map.md`、`docs/ref/local_agent_up.md`、三輪 `/grill-me` 決策、R3-1 裁決（`B-01`、`B-07`）、R3-2 契約補強、R3-3 裁決（`B-01`–`B-05`）  
> **規範標準**：`Workflow-for-Agent/workflow.md` 階段 1 規格規範

---

## 1. 專案概述與系統架構

### 1.1 目標與範圍
`DaruiUpdater` 是一套無本地 LLM 推論依賴的確定性 Instagram 發文與排程系統，採用「**純 Python 核心 + Pydantic v2 嚴格校驗 + 官方 Instagram Login Graph API (`graph.instagram.com/v22.0`) 主軌 + Chrome CDP (`:9222`) 補位軌 + 單檔 SQLite 狀態機與防重發帳本 + macOS `launchd` 排程喚醒 + Textual 4 視圖 TUI**」架構。

### 1.2 系統邊界
- **納入範圍（In-Scope）**：
  - `media_inbox/` 兩層自由目錄掃描、GPS 脫敏 EXIF 讀取、`batch_meta.yaml` 雙層覆蓋。
  - 靜態圖片格式（`.jpg`、`.jpeg`、`.png`、`.webp`、`.heic`，大小寫不敏感；HEIC 經 `pillow-heif` 解碼）。
  - Pydantic v2 `strict=True, extra="forbid"` 全欄位 Fail-Fast 驗證。
  - Jinja2 文案範本引擎（保留 YAML 欄位宣告檔、條件區塊、多版型切換）。
  - 複合搜尋系統（IG 帳號漏斗：L1 記憶庫 + 選配 L2 Business Discovery + L3 CDP；外部 Bangumi / MediaWiki 非同步搜尋）。
  - 場次日曆交叉核對（`events_calendar.yaml`）與協作者 / 照片人物標記設定。
  - Pillow 圖片前處理（sRGB JPEG 轉檔、置中裁切、單檔 ≤ 8 MB、原圖唯讀）。
  - `TempMediaStorage` Protocol 與 `LocalMockStorage`（正式雲端圖床預留 Adapter）。
  - 混合雙軌執行路由器（官方 `graph.instagram.com/v22.0` 主軌 + Chrome CDP `:9222` 補位軌）。
  - 單檔 SQLite（`0600` 權限）整合排程狀態機（含 `SCHEDULED_ON_IG` 與崩潰租約回收）及 SHA-256 順序無關集合指紋帳本（支援 `force_redraft` 遞增 `repost_seq`）。
  - 兩階段單次 `confirm_token`（TTL 900 秒）與 macOS `launchd` 排程喚醒。
  - Textual 4 視圖終端機介面（Inbox & Drafts、IG Search Modal、Schedule Queue & History、Health & Auth）。
- **排除範圍（Out-of-Scope）**：
  - 影片格式（`.mp4`、`.mov`）、`ffmpeg` 轉碼與 `REELS` / `VIDEO` 容器發布（傳入影片檔直接拒絕，錯誤碼 `UNSUPPORTED_MEDIA_FORMAT`）。
  - 本地推論模型（`llama.cpp`、Gemma、`gemini_bridge`、`agent_core`、`google-antigravity`）。
  - FastAPI Web UI（`:8095`）。
  - 正式雲端圖床（Cloudflare R2 / Cloudinary）金鑰綁定與生產上傳實作（Stage 2 僅實作 Protocol 與 `LocalMockStorage`）。
  - 繞過登入、2FA、CAPTCHA 或任何反爬蟲挑戰之邏輯。

### 1.3 系統分層與資料流架構（ASCII）

```text
+-------------------------------------------------------------------------------+
| [Presentation Layer] Textual 4-View TUI / CLI (全鍵盤操作・即時校驗紅綠燈)      |
|   View 1: Inbox & Drafts (表單 + 預覽 + Wiki/Bangumi 300ms Debounce 補全)      |
|   View 2: [S] IG Search Modal (L1/L2?/L3 來源標籤 + 一鍵寫入記憶庫)            |
|   View 3: [Q] Schedule Queue & History (狀態機操作 + SHA-256 歷史帳本)         |
|   View 4: Health & Auth (Token 天數 / Storage Mock / CDP 登入態 / Selector)    |
+---------------------------------------+---------------------------------------+
                                        │
                                        ▼
+-------------------------------------------------------------------------------+
| [Core & Validation Layer] 確定性核心（純 Python・無外部網路強制依賴）           |
|   • Pydantic v2 Strict Schemas (strict=True, extra="forbid")                  |
|   • Inbox Scanner (2-level) + EXIF Reader (GPS stripped) + batch_meta.yaml    |
|   • Jinja2 Template Engine (YAML schema + <=2200 chars + zero leftover braces)|
|   • Event Calendar Verifier (events_calendar.yaml + ±1d EXIF diff)            |
|   • Pillow + pillow-heif Media Prep (sRGB JPEG <= 8MB; 原圖嚴格唯讀)           |
|   • Guards: DomainGuard / MediaGuard / ApprovalTokenStore (TTL 900s)          |
+---------------------+---------------------------------+-----------------------+
                      │                                 │
                      ▼                                 ▼
+-------------------------------------+ +---------------------------------------+
| [Search Layer] CompositeSearch      | | [Storage Layer] SQLite (0600, WAL)    |
|  IG Handle Funnel:                  | |  • schedule_jobs (狀態機 + lease 鎖)  |
|   L1: known_handles + rapidfuzz     | |  • publish_history (repost_seq 可重發) |
|   L2: FB Business Discovery (選配)  | |  • approval_tokens (單次 / TTL 900s)   |
|   L3: CDP XHR Intercept / DOM (15m) | |  • search_cache (15m TTL)             |
|  Work/Char Async Providers:         | |  • media_staging_log (清理稽核紀錄)    |
|   httpx Bangumi + Wiki (Fail-Soft)  | +---------------------------------------+
+-------------------------------------+                     │
                                                            ▼
+-------------------------------------------------------------------------------+
| [Execution & Scheduler Layer] Hybrid Execution Router + launchd               |
|   主軌 Instagram Login Graph API       │   補位軌 Chrome CDP (:9222)           |
|    https://graph.instagram.com/v22.0  │    • 模糊搜尋 Coser (XHR/DOM)          |
|    • 單圖/輪播 (1–20張) + 容器輪詢    │    • 個人帳號 Profile 404 驗證         |
|    • collaborators (父) / user_tags(子)│    • 免圖床直傳 (顯式開啟才降級)       |
|    • 60d Token 自動續期                │    • ig_native 排程 (confirm 當下執行) |
|    • TempMediaStorage Protocol (Mock) │    • @mention Typeahead 綁定           |
|   排程觸發：macOS launchd（worker run-due 每 300s；Token 續期每 30 天）        |
+-------------------------------------------------------------------------------+
```

### 1.4 Handle 與 `@` 符號資料流規則

適用範圍涵蓋所有 Handle 欄位：`coser_handle`、`collaborator`、`photo_tag_handles`、`mentions`、`user_tags[].username`。

```text
TUI 互動輸入框：允許 "@coser_id" 或 "coser_id" ──(自動去前導 @)──┐
YAML / API 入口：僅允許 "coser_id" (含 @ 直接報 INVALID_FORMAT) ─┼──► 內部模型 (Pydantic / SQLite)
                                                                 │    handle = "coser_id"
                                                                 ▼
執行與渲染層：
  • IG / FB Graph API (user_tags / collaborators / Discovery) ──► "coser_id" (無 @)
  • Chrome CDP (照片標記與協作者輸入框)                         ──► "coser_id" (無 @)
  • Jinja2 文案渲染 / CDP Caption @mention Typeahead          ──► "@coser_id" (自動補 @)
```

### 1.5 時間格式與確定性雜湊規範
- **UTC 時間字串**：SQLite 與 Token JSON 所有 `*_utc` 欄位一律採精確 ISO-8601 UTC 格式 `YYYY-MM-DDTHH:MM:SSZ`（例：`2026-12-26T12:00:00Z`），確保 SQLite 字串比較等價於時間序。
- **顯示與輸入預設時區**：`Asia/Taipei`（`UTC+08:00`）；無時區之排程輸入字串一律視為 `Asia/Taipei` 後轉存 UTC。
- **`fingerprint_sha256`（順序無關集合指紋）**：對批次內每個媒體檔計算原始位元組 SHA-256（小寫 hex，**保留同內容重複檔案**），依字典序 `sorted()` 排序後以 `"\n"` 串接，再對 UTF-8 位元組取 SHA-256 小寫 hex。
- **`payload_sha256`（核可綁定雜湊）**：對正規化後之 `{"payload": PostPayload.model_dump(mode="json"), "options": ExecutionOptions.model_dump(mode="json")}` 執行 `json.dumps(..., sort_keys=True, ensure_ascii=False, separators=(",", ":"))`，再對 UTF-8 位元組取 SHA-256 小寫 hex。

---

## 2. 功能需求與驗收標準（FR / AC）

### FR-01：收件匣最多四層掃描與 GPS 脫敏 EXIF 分析
- **描述**：唯讀掃描 `media_inbox/` 最多四層子目錄（`MAX_SCAN_DEPTH = 4`，Depth `1..4`），忽略隱藏檔（`.` 開頭）與 `batch_meta.yaml`，只收集靜態圖片格式（`.jpg`、`.jpeg`、`.png`、`.webp`、`.heic`，大小寫不敏感）。邊界規則如下：
  - `media_inbox/` 根目錄直放之圖檔：略過，計入掃描報告 `root_files_ignored`。
  - 深度 `>= 5` 層（如 `a/b/c/d/e/img.jpg`）：略過，計入 `depth_exceeded_ignored`。
  - 若父層與其下子層同時各含圖檔：各自視為獨立 `InboxBatch`，`batch_id` 為相對 `media_inbox/` 之 POSIX 路徑（例：`乙醚`、`乙醚/1`、`2026/CWT74/Day1/乙醚`）。
  - 傳入影片檔（`.mp4`、`.mov`）：該批次附加阻擋錯誤 `UNSUPPORTED_MEDIA_FORMAT`（`is_blocked = True`）。
- **欄位合併（多層優先序）**：`explicit` > `saved_draft` > `batch_meta.yaml`（由淺到深 `L1 < L2 < L3 < L4` 執行**淺層鍵覆蓋**，即下層鍵存在時完整覆蓋上層值，包含 `list` 型別與顯式 `null`）> 自動推算（EXIF 拍攝日 / 場次日曆 / 預設值）。
- **多圖 EXIF 聚合**：讀取每張圖之 `DateTimeOriginal`、寬高、方向（`width > height` → `landscape`、`height > width` → `portrait`、`width == height` → `square`）；`exif_summary.shot_date` 取最早日期（`min`），同時保存 `shot_date_min`、`shot_date_max` 與 `per_file_dates`；僅同時存在 `portrait` 與 `landscape` 時觸發 `carousel_aspect_warning`（`square` 不觸發混用警告）。
- **關鍵字萃取規則（已併入上方簽名區塊）**：`query_tokens` 僅自資料夾名稱萃取。
- **輸入 / 函數簽名**：`discover_inbox_batches(inbox_root: Path, *, db_path: Path | None = None, drafts_dir: Path | None = None, calendar_path: Path | None = None, template_id: str = "ig_cosplay_event_v1", max_depth: int = MAX_SCAN_DEPTH) -> ScanReport`（未傳 `db_path` 時預設 `already_posted=False`；`media_paths` 依檔名字典序排序並於 `payload_json` 內以相對 `media_inbox/` 之 POSIX 路徑序列化）；欄位合併輔助函式：`merge_batch_fields(subdir_meta: dict | None, grandchild_meta: dict | None, saved_draft: dict | None, explicit: dict | None, auto_fields: dict | None, *, meta_layers: Sequence[dict | None] | None = None) -> dict[str, Any]`。
- **輸出型別**：`ScanReport`（含 `batches: list[InboxBatch]`、`empty_batches: list[str]`、`root_files_ignored: list[Path]`、`depth_exceeded_ignored: list[Path]`，見 §4.7）。
- **關鍵字萃取規則**：僅針對資料夾名稱（不含檔名）依 `_`、`-`、空白切詞，移除日期字串（`YYYY-MM-DD`、`YYYYMMDD`、`YYYY.MM.DD`）、場次代碼（`^[A-Za-z]{1,8}[0-9]{1,4}$`）與天數標記（`Day\d+`、`D\d+`），產生 `query_tokens`。
- **驗收標準**：
  - `AC-01` `[正常]`：Given `media_inbox/乙醚/1/` 內含 3 張合法 JPEG（皆含 GPS EXIF 與 `DateTimeOriginal=2026-12-12`）與 1 份合法 `batch_meta.yaml`，When 執行 `discover_inbox_batches(inbox_root)`，Then 回傳 `ScanReport` 且 `len(report.batches) == 1`、`report.root_files_ignored == []`、`report.depth_exceeded_ignored == []`、`batch = report.batches[0]` 滿足 `batch.batch_id == "乙醚/1"`、`len(batch.media_paths) == 3`、`batch_meta.yaml` 未出現在 `batch.media_paths`、`batch.exif_summary.shot_date == date(2026, 12, 12)`、輸出物件完全不包含 `GPSInfo` / `gps` / 經緯度鍵值，且 `media_inbox/` 內所有檔案 SHA-256 與掃描前相同。
  - `AC-02` `[正常]`：Given `media_inbox/batch_12/` 含 12 張合法 JPEG 且同時包含 `portrait`（`2:3`）與 `landscape`（`3:2`）照片，When 執行掃描，Then `report.batches[0].warnings` 同時包含 `"carousel_over_10_warning"` 與 `"carousel_aspect_warning"`，且 `is_blocked == False`。
  - `AC-03` `[正常]`：Given `media_inbox/event/sub/` 上層 `event/batch_meta.yaml` 設定 `event_code: "CWT74"`、`day_num: 1`、`collaborator: "yaru_tsukumo"`、`extra_hashtags: ["#A"]`，下層 `sub/batch_meta.yaml` 設定 `day_num: 2`、`collaborator: null`、`extra_hashtags: ["#B"]`，且 `explicit` 傳入 `coser_handle: "demo_coser"`，When 執行 `merge_batch_fields(...)`，Then 結果為 `event_code == "CWT74"`、`day_num == 2`、`collaborator is None`、`extra_hashtags == ["#B"]`、`coser_handle == "demo_coser"`。
  - `AC-04` `[異常]`：Given 某批次含 21 張合法圖片或 1 個 `.mp4` 檔案，When 執行掃描與驗證，Then 回傳 `is_blocked == True`，錯誤碼分別為 `"EXCEEDS_CAROUSEL_LIMIT"` 或 `"UNSUPPORTED_MEDIA_FORMAT"`。
  - `AC-05` `[異常]`：Given `batch_meta.yaml` 含不在 16 個白名單內的鍵（例：`unknown_key: 1`），When 載入該檔案並執行 `discover_inbox_batches`，Then 不中斷整體掃描，該批次 `batch.is_blocked == True` 且 `batch.errors` 包含 `code == "UNKNOWN_META_KEY"` 之 §4.3 錯誤物件（單檔載入函式直接呼叫則拋出 `DaruiValidationError`）。

### FR-02：嚴格參數校驗（Pydantic v2 Fail-Fast）
- **描述**：所有進入草稿、佇列、Stage Token 與發布執行之資料，皆須通過 `ConfigDict(strict=True, extra="forbid")` 模型驗證。**正規化邊界（完整 5 項白名單）**：僅允許在專用入口函式或 `field_validator(mode="before")` 執行以下 5 項明確正規化，其餘欄位一律嚴格原樣檢驗（數值型別 `int`、`float` 嚴禁 `bool` 與字串隱式轉型）：
  1. `media_paths`：JSON / YAML 字串陣列轉 `list[Path]`。
  2. `work_name` / `character_name`：去除前後空白。
  3. `extra_hashtags`：缺失 `#` 時補單一 `#` 前綴。
  4. `collaborator`：空字串 `""` 轉 `None`（關閉協作者）。
  5. `batch_meta.yaml` 的 `photo_tag_handle`（`str | list[str] | None`）轉為 `PostPayload.photo_tag_handles: list[str]`（`None` → `[]`、單一 `str` → `[s]`）。
- **輸入**：`PostPayload` 與 `ExecutionOptions` 原始欄位字典。
- **輸出**：通過驗證之 `PostPayload` / `ExecutionOptions` / `BatchMeta` 實例；違規時依 §4.3 統一拋出 `DaruiValidationError(envelope)`（CLI / TUI 邊界序列化為 §4.3 JSON 信封）。
- **時間窗口驗證層級**：`PostPayload` 僅驗證 `schedule_at` 之 ISO-8601 格式與互斥/成對規則；**動態時間窗口（`> now`、`ig_native` 限 `+20m ~ +75d`）僅於入口函式與 `stage_job(..., now=...)` 執行，從 SQLite 反序列化 `payload_json` 時不重驗 `> now`**。
- **驗收標準**：
  - `AC-06` `[正常]`：Given 合法 `PostPayload`（`coser_handle="demo_coser"`、`year=2026`、`month_abbr="Dec."`、`day=12`、`event_code="CWT74"`、`day_num=1`、`media_paths` 3 張、`extra_hashtags=["#角色名"]`），When 執行模型驗證，Then 回傳有效實例（`collaborator == "yaru_tsukumo"`、`photo_tag_scope == "first"`、`schedule_mode == "local_queue"`；註：`#{event_code_lower}` 預設注入由 `FR-03` 執行、必要性檢查由 `FR-04` 執行）。
  - `AC-07` `[異常]`：Given `year=True`（bool 偽裝 int）或 `year="2026"`（字串偽裝 int），When 執行 `PostPayload` 驗證，Then 拋出 `DaruiValidationError`，其 `envelope` 滿足 `status == "validation_error"`、`field == "year"`、`code == "INVALID_TYPE"`。
  - `AC-08` `[異常]`：Given `batch_meta.yaml` 或 API 入口傳入 `coser_handle="@demo_coser"`，或任何入口傳入 `"demo..coser"` / `"demo."`，When 執行驗證，Then 拋出 `DaruiValidationError`，`field == "coser_handle"`、`code == "INVALID_FORMAT"`。
  - `AC-09` `[正常]`：Given TUI 互動入口函式 `normalize_tui_handle("@demo_coser")`（相容單一位置參數或關鍵字參數 `raw_handle`），When 執行正規化，Then 回傳不含 `@` 之 `"demo_coser"`。
  - `AC-10` `[異常]`：Given `year=2026`、`month_abbr="Feb."`、`day=30`，When 執行實曆日驗證，Then 拋出 `DaruiValidationError`，`field == "day"`、`code == "INVALID_CALENDAR_DATE"`。
  - `AC-39` `[異常]`：Given TUI 呼叫 `normalize_tui_handle(raw_handle="@b", coser_handle="a")` 同時傳入兩組不一致值，When 執行正規化，Then 拋出 `DaruiValidationError`，`field == "coser_handle"`、`code == "CONFLICTING_HANDLE_INPUT"`。

### FR-03：Jinja2 文案範本引擎與正規化
- **描述**：以 Jinja2 `SandboxedEnvironment(undefined=StrictUndefined)` 渲染文案，搭配 YAML 範本宣告檔（見 §4.6）。自動將範本 `default_hashtags`（含 `#{event_code_lower}`）與 `extra_hashtags` 合併，依**不分大小寫去重且保留首次出現之大小寫**；每個 Hashtag 須符合 `^#[^\s#]{1,60}$`（支援 CJK 字元）。`hashtag_placement="block"` 時以單一空白 `" "` 串接 `normalized_hashtags` 置於 `"\n\n"` 後方；`hashtag_placement="inline"` 時同樣以單一空白 `" "` 串接填入 `{{ hashtags_inline }}`。`mentions` 數量上限 `20`（不計入 `coser_handle` 主體欄位），於範本 `body_block` / `body_inline` 若非空則自動附加 `@mention` 列表（空格分隔）。`mention_segments` 以 `(kind, text)` 表示，其中 `kind="mention"` 之 `text` 含前導 `@` 且涵蓋主體 `coser_handle` 與 `mentions` 陣列項目。總字數以 Python `len(text)`（Unicode code point）計算，上限 `2200`；渲染後嚴禁殘留 `{` 或 `}`（含 `work_name` 字面含大括號亦拒收，以防範本注入或未替換佔位）。
- **輸入**：`template_id: str`、通過 `FR-02` 的 `PostPayload`、`hashtag_placement`、`mention_mode`。
- **輸出**：`RenderedCaption`（見 §4.7）。
- **驗收標準**：
  - `AC-11` `[正常]`：Given `template_id="ig_cosplay_event_v1"`、`coser_handle="demo_coser"`、`event_code="CWT74"`、`extra_hashtags=["#Cosplay", "#cosplay", "#RoleA"]`、`hashtag_placement="block"`，When 執行渲染，Then 內文含 `"@demo_coser"`（單個 `@`）、`normalized_hashtags` 依首見大小寫去重且含 `"#cwt74"` 與 `"#Cosplay"`、主文與 hashtag 區塊以 `"\n\n"` 分隔、`char_count <= 2200`，且 `text` 不含 `{` 或 `}`。
  - `AC-12` `[異常]`：Given 合併後去重之 Hashtag 數量為 0 或 31，或 `mentions` 數量為 21，When 執行建構，Then 回傳 `validation_error`，錯誤碼分別為 `"HASHTAG_COUNT_OUT_OF_RANGE"` 或 `"MENTION_LIMIT_EXCEEDED"`。
  - `AC-13` `[異常]`：Given 渲染後文案 `len(text) == 2201` 或包含字元 `"{"` / `"}"`，When 執行驗證，Then 回傳 `validation_error`，錯誤碼分別為 `"CAPTION_TOO_LONG"` 或 `"UNRESOLVED_TEMPLATE_BRACE"`。

### FR-04：發佈前場次日曆交叉核對與防錯校驗
- **描述**：比對 `config/events_calendar.yaml` 中的場次代碼、`aliases`、`day_num` 與 `(year, month_abbr, day)`；若 `event_code` 存在於日曆但 `day_num` 不在該場次 `days` 內，一律回傳阻擋錯誤 `EVENT_DATE_MISMATCH`。批次內 EXIF 拍攝日誤差僅比對 `per_file_dates` 中非 `None` 之照片（`max(|photo_date - event_date|) <= exif_max_day_diff`，預設 `1` 天，可於 `events_calendar.yaml` 頂層覆寫）；若部分或全部照片缺 EXIF `DateTimeOriginal`（值為 `None`，常見於 PNG/WebP/截圖），則略過該圖日期差並附加 warning `EXIF_DATE_MISSING`（不阻擋）。驗證 `RenderedCaption.normalized_hashtags` 必含 `#{event_code_lower}`（亦接受該場次自身於 `events_calendar.yaml` 登錄之任一 `#<alias>`）且不得包含**已在 `events_calendar.yaml` 登錄的其他場次代碼或其別名**（避免誤殺 `#EVA01`、`#A2`）。
- **選配 `handle_verifier` 契約**：若呼叫端注入 `handle_verifier(handle: str) -> Literal["exists", "not_found", "error"]`，預設實作透過 Chrome CDP `:9222` 開啟 `https://www.instagram.com/{handle}/`，HTTP 回應 404 或頁面含 `"Sorry, this page isn't available."` / `"很抱歉，此頁面無法使用。"` / `"このページはご利用いただけません。"` 判定為 `"not_found"`（產生阻擋錯誤 `HANDLE_NOT_FOUND`）；單次逾時 5 秒、重試 1 次間隔 1 秒，仍失敗則降級 `handle_verify_skipped` warning。
- **輸入**：`PostPayload`、`ExecutionOptions`、`RenderedCaption`、`ExifSummary`、`events_calendar.yaml`、選配 `handle_verifier`。
- **輸出**：`VerificationReport`（見 §4.7）。
- **驗收標準**：
  - `AC-14` `[正常]`：Given `events_calendar.yaml` 定義 `CWT74` `Day1` 為 `2026-12-12`、`FF47` 為他場次，且 `PostPayload` 日期為 `2026-12-12`、3 張照片 EXIF 分別為 `2026-12-12` 與 `2026-12-13`（最大誤差 1 天）、最終 Hashtag 含 `"#cwt74"` 與 `"#EVA01"`（非他場次），When 執行校驗，Then `passed == True` 且 `blocking_errors == []`。
  - `AC-15` `[異常]`：Given `PostPayload` 為 `event_code="CWT74"`、`day_num=1`、`date=2026-12-14`（與日曆不符）或最終 Hashtag 含 `"#ff47"`（已登錄他場次代碼）或漏填 `"#cwt74"`，When 執行校驗，Then `passed == False`，`blocking_errors` 分別包含 `"EVENT_DATE_MISMATCH"`、`"CONFLICTING_EVENT_HASHTAG"` 或 `"MISSING_EVENT_HASHTAG"`。
  - `AC-16` `[異常]`：Given 批次中任一張照片 EXIF 拍攝日為 `2026-12-10` 而場次日為 `2026-12-12`（誤差 2 天 > `exif_max_day_diff=1`）且 `exif_override_reason` 為 `None`，When 執行校驗，Then `passed == False` 並回傳阻擋錯誤 `"EXIF_DATE_DIFF_EXCEEDED"`；若 `exif_override_reason` 非空，則降級為 `warnings` 紀錄並放行。

### FR-05：複合搜尋系統（IG 漏斗 + 外部 Bangumi / Wiki）
- **描述**：實作統一 `SearchProvider` Protocol 與 `CompositeSearchProvider`；所有來源回傳之 `score` 正規化至 `[0.0, 1.0]`，統一寫入 SQLite `search_cache`（鍵公式 `f"{scope}:{source}:{query.strip().lower()}"`，TTL 900 秒；L3 查快取順序為先查 `cdp_xhr`，未命中再查 `cdp_dom`）。`SearchItem.label` 固定格式為 `f"[{source_tag}] {display_text}"`，`source_tag` 映射：`local_memory` → `"歷史"`、`official_api` → `"API"`、`cdp_xhr` → `"IG-XHR"`、`cdp_dom` → `"IG-DOM"`、`bangumi` → `"Bangumi"`、`wiki` → `"Wiki"`、`moegirl` → `"Moegirl"`。
  1. **IG Handle 漏斗（`scope="ig_handle"`）**：
     - **L1（必執行）**：讀 `config/known_handles.local.yaml`，以 `rapidfuzz.fuzz.WRatio / 100.0` 評分，門檻 `>= 0.70`。
     - **L2（選配）**：僅當 `expand_remote=True`、`query` 符合 `^[A-Za-z0-9._]{1,30}$`、`settings.yaml` 中 `search.enable_business_discovery == true`、且 `.runtime/ig_api_token.json` 含 `fb_graph_token` 與 `fb_ig_user_id` 時，呼叫 `GET https://graph.facebook.com/v22.0/{fb_ig_user_id}?fields=business_discovery.username({query}){username,name,followers_count}`（`access_token` 以 HTTP Header `Authorization: Bearer {fb_graph_token}` 傳遞，命中分數固定 `1.0`）；未配置時直接略過進入 L3。
     - **L3（`expand_remote=True` 時執行）**：先查 `search_cache`；未命中則經 Chrome CDP `:9222` 開啟 `https://www.instagram.com/` 執行搜尋，**主策略**攔截符合 `*/api/v1/web/search/topsearch/*` 或 `*/web/search/topsearch/*` 之 XHR JSON（取 `users[].user.username`, `full_name`, `is_verified`，評分取 `max(WRatio(query, username), WRatio(query, full_name)) / 100.0`）；**降級策略**（XHR 格式異常或逾時 5 秒）依外置 **`config/ig_selectors.yaml`**（見 §4.6）之 `search_input` 與 `search_result_items` 解析 DOM Search Drawer。若 `L2` 遇查無個人帳號或 HTTP 401/190，則靜默記入 `degraded_sources` 並續行 L3。
  2. **外部作品 / 角色非同步搜尋（`scope="work" | "character"`）**：透過 `asyncio.gather` 併發查詢 `[歷史]`（`known_handles.local.yaml` 之 `work_character_history`）與以下外部端點（皆帶 Header `User-Agent: DaruiUpdater/0.1 (local-personal-tool)`、單次逾時 5000ms、不重試直接降級，`CancelledError` 強制向上傳遞，所有外部結果以 `rapidfuzz.fuzz.WRatio(query, title) / 100.0` 統一正規化 `score`）：
     - **Bangumi（`work`）**：`GET https://api.bgm.tv/search/subject/{query}?type=2&responseGroup=small&max_results=10`
     - **Bangumi（`character`）**：`POST https://api.bgm.tv/v0/search/characters`，JSON body `{"keyword": query, "limit": 10}`
     - **Wikipedia（`work` / `character`）**：`GET https://zh.wikipedia.org/w/api.php?action=opensearch&search={query}&limit=10&format=json`
     - **Moegirl（`work` / `character`）**：`GET https://zh.moegirl.org.cn/api.php?action=opensearch&search={query}&limit=10&format=json`
  3. **CDP 登入 / 2FA / CAPTCHA 偵測條件**：URL 包含 `/accounts/login`、`/challenge/`、`/two_factor`，或頁面 DOM 存在 `input[name="verificationCode"]` 或 `iframe[src*="captcha"]` → 立即中止、截圖至 `.runtime/screenshots/auth_<YYYYMMDDTHHMMSSZ>.png`，回傳 `status="auth_required"`（禁止任何繞過嘗試）。
- **輸入**：`query: str`、`scope: Literal["ig_handle", "work", "character"]`、`expand_remote: bool`。
- **輸出**：`SearchResponse`（見 §4.7）。
- **驗收標準**：
  - `AC-17` `[正常]`：Given `known_handles.local.yaml` 含別名 `"乙醚"` 對應 `"yite_cos"`，When 以 `scope="ig_handle"`、`query="乙醚"`、`expand_remote=False` 查詢，Then 僅命中 L1（HTTP 與 CDP 呼叫次數皆為 0），回傳 `source == "local_memory"`、`value == "yite_cos"`、`needs_confirm == True`、`0.0 <= score <= 1.0`。
  - `AC-18` `[正常]`：Given `scope="ig_handle"`、`query="demo_coser"`、`expand_remote=True`、L1 未命中，When 未配置 `fb_graph_token` 時，Then 直接跳過 L2 呼叫 L3（XHR mock 回傳候選）並寫入 `search_cache`（TTL 900 秒）；When 已啟用 `enable_business_discovery` 且配置 `fb_graph_token` 時，Then 先呼叫 L2，命中即回傳 `source == "official_api"` 且 `needs_confirm == True`。
  - `AC-19` `[正常]`：Given 使用 `respx`/Mock Transport 模擬外部回應，`scope="work"` 且 `query="葬送的芙莉蓮"`，When 透過 `CompositeSearchProvider` 併發查詢（無真實外網依賴），Then 合併回傳含 `[歷史]`、`[Bangumi]`、`[Wiki]`、`[Moegirl]` 標籤的候選清單，去重後依 `score` 降序排列。
  - `AC-20` `[異常]`：Given Mock 模擬 Bangumi API 逾時（5 秒）或 HTTP 503，When 查詢 `scope="work"`，Then 攔截例外（`CancelledError` 除外），回傳其餘成功來源結果，`degraded_sources` 包含 `"bangumi"`，不拋出未捕捉例外。
  - `AC-21` `[異常]`：Given L3 CDP 搜尋頁面 URL 轉向 `/accounts/login` 或偵測到 `iframe[src*="captcha"]`，When 執行搜尋，Then 立即中止並於 `.runtime/screenshots/` 產生 `auth_*.png`，回傳 `status == "auth_required"`。

### FR-06：Pillow 圖片前處理與 `TempMediaStorage` 暫存抽象層
- **描述**：
  1. 透過 Pillow + `pillow-heif` 唯讀開啟 `media_inbox/` 靜態圖片（`.jpg/.jpeg/.png/.webp/.heic`），執行 `ImageOps.exif_transpose` 修正方向、RGBA/LA/P 透明通道以白底 `#FFFFFF` 合成轉 RGB、若非 `"original"` 則依目標 `aspect_ratio`（`"1:1"`、`"4:5"`、`"16:9"`）執行**置中裁切（Center Crop）**（若為 `"original"` 且寬高比 `< 0.8` 或 `> 1.91` 則附加 warning `ASPECT_RATIO_OUT_OF_IG_RANGE`）、去除 ICC/GPS EXIF，輸出至 `.runtime/prepared/<job_id>/<index:02d>.jpg`（先寫入 `.runtime/prepared/.tmp_<job_id>_<pid>/`，若目標目錄已存在則先 rename 舊目錄為 `.bak_<job_id>_<pid>` 再執行 `os.replace` 並移除備份，避免非空目錄置換失敗）。發布完成並清理暫存後一併刪除 `.runtime/prepared/<job_id>/`。
  2. 壓縮策略：初始品質 `92`，若檔案 `> 8 * 1024 * 1024` bytes 則每次品質減 `6`（最低 `60`）；仍超標則依長邊縮至 `1440 px` 並重設品質 `92 → 60` 遞減；仍超標則縮至 `1080 px` 再遞減一次；仍超標則拒絕並回報 `PREPARED_MEDIA_TOO_LARGE`。
  3. 觸發時機：`dry_run` 預覽或 `worker run-due` / `ig_native` 正式執行時呼叫。
  4. `TempMediaStorage` Protocol 與 `LocalMockStorage`（`object_key` 固定格式為 `f"{job_id}/{index:02d}_{sha256[:12]}.jpg"`；寫入 `.runtime/mock_storage/<object_key>`，回傳 `https://mock.local.invalid/<object_key>`、`cleanup_status="pending"`）；**由呼叫端（Router）負責將每次上傳與清理寫入 SQLite `media_staging_log`**，發布或上傳無論成功/失敗皆在 `finally` 呼叫 `delete()` 並更新 `deleted_at_utc`。
- **輸入**：`media_paths: list[Path]`（1..20 張）、`job_id: str`、`aspect_ratio: Literal["original", "1:1", "4:5", "16:9"]`。
- **輸出**：`PrepareMediaResult(items: list[PreparedMedia], warnings: list[str])`（`warnings` 承載 `"ASPECT_RATIO_OUT_OF_IG_RANGE"`）與 `list[TempUploadResult]`（見 §4.7）。
- **驗收標準**：
  - `AC-22` `[正常]`：Given 1 張 15 MB 含 RGBA 與 GPS EXIF 之 PNG，且 `aspect_ratio="4:5"`，When 執行 `prepare_media()`，Then 回傳 `PrepareMediaResult`，其 `items[0]` 為 RGB 模式 JPEG、寬高比 `4:5`（誤差 ≤ 1 px）、大小 `<= 8388608` bytes、無 GPS EXIF，且 `media_inbox/` 原檔 SHA-256 不變。
  - `AC-23` `[正常]`：Given `LocalMockStorage` 已上傳 3 張暫存檔，When Graph API 流程結束（不論成功或例外），Then `finally` 呼叫 3 次 `delete()`，`.runtime/mock_storage/` 內該 `job_id` 檔案數為 `0`，且 `media_staging_log` 中 3 筆皆為 `deleted_at_utc IS NOT NULL`。
  - `AC-24` `[異常]`：Given 圖片路徑含 `..` 或 symlink 指向 `media_inbox/` 外，或單檔 > 100 MB，或副檔名為 `.mp4`，When 檢查，Then 拋出 `DaruiError`，錯誤碼分別為 `"MEDIA_PATH_ESCAPE"`、`"MEDIA_FILE_TOO_LARGE"` 或 `"UNSUPPORTED_MEDIA_FORMAT"`。

### FR-07：兩階段人工核可與混合雙軌執行路由器
- **描述**：
  1. **`stage` 階段（簽名：`stage_job(payload, options, *, db_path, fingerprint_sha256, now: datetime | None = None) -> StageResult`）**：
     - 由 SQLite `publish_history` 查詢 `fingerprint_sha256` 判定 `already_posted`；若 `already_posted == True` 且 `options.force_redraft == False`，拋出 `DaruiError(code="ALREADY_POSTED")`。
     - 動態時間窗口校驗一律在此執行：`schedule_at`（若有值）須 `> now`；`ig_native` 須介於 `now + 20 分鐘` 至 `now + 75 天`（違規拋出 `DaruiError(code="IG_NATIVE_SCHEDULE_OUT_OF_RANGE")`）。
     - 當 `schedule_mode == "ig_native"` 且 `options.execution_mode == "official_api"` 時，**先將 `options.execution_mode` 正規化映射為 `"ig_native"`**，再計算 `payload_sha256` 並寫入 `execution_options_json`。
     - 檢查 `schedule_mode × execution_mode` 合法組合矩陣（違規即拒絕並回報 `INCOMPATIBLE_EXECUTION_MODE` 或 `SCHEDULE_TIME_REQUIRED`）：

| `schedule_mode` | `execution_mode` | `schedule_at` 要求 | 行為 |
| :--- | :--- | :--- | :--- |
| `local_queue` | `official_api` | `None`（立即）或 `> now` | 寫入 `SCHEDULED`，由 `worker run-due` 喚醒走官方主軌。 |
| `local_queue` | `cdp_fallback` | `None`（立即）或 `> now` | 僅當 `settings.execution.allow_cdp_fallback == true` 允許；否則回報 `CDP_FALLBACK_DISABLED`。由 `worker run-due` 走 CDP 補位軌。 |
| `local_queue` | `ig_native` | 禁止 | 拒絕並回報 `INCOMPATIBLE_EXECUTION_MODE`。 |
| `ig_native` | `ig_native` 或預設值（`official_api` 自動映射為 `ig_native`） | **必填**且限 `+20m ~ +75d` | `schedule_at=None` 時回報 `SCHEDULE_TIME_REQUIRED`；`confirm` 當下立即經 CDP 排程，成功轉 `SCHEDULED_ON_IG`。 |
| `ig_native` | `cdp_fallback` | 禁止 | 拒絕並回報 `INCOMPATIBLE_EXECUTION_MODE`。 |

     - **`schedule_start` + `schedule_interval_hours` 語意**：僅用於多批次錯開規劃函式 `compute_staggered_schedule(batches, start_at, interval_hours)`——依 `batch_id` 字典序升序遞增分配 `schedule_at = start_at + idx * interval_hours`；若目標 `schedule_mode == "ig_native"` 且任一批次分配時間超出 `+20m ~ +75d`，立即拒絕整批並回報 `IG_NATIVE_SCHEDULE_OUT_OF_RANGE`。單一 `PostPayload` 進入 `stage_job` 時必須已展開為具體 `schedule_at`（不可殘留 `schedule_start` / `schedule_interval_hours`）。
     - **`dry_run=True` 語意**：`stage_job` 正常建立 `schedule_jobs`（`status="PENDING_APPROVAL"`）與 `approval_tokens`；`confirm_job` 核銷 token 後若為 `dry_run=True`，**立即同步執行**轉檔 + `TempMediaStorage` 上傳/清理 + 請求組裝驗證（**跳過真實外部發布 API 與 CDP 動作**），終態標記為 `DRY_RUN_DONE`，且**嚴禁寫入 `publish_history`**（避免污染防重發帳本）。
     - 建立 `approval_tokens`（CSPRNG 32 bytes base64url、存 SHA-256、TTL 900 秒、綁定 `job_id` 與 `payload_sha256`）。
  2. **`confirm` 階段（簽名：`confirm_job(job_id: str, confirm_token: str) -> PublishResult`）**：SQLite `BEGIN IMMEDIATE` 原子核驗 token 存在、未過期、未使用且與該 `job_id` 之 `schedule_jobs.payload_sha256` 吻合，立即寫入 `used_at_utc`；依上表分流（`local_queue` 轉 `SCHEDULED`、`dry_run` 轉 `DRY_RUN_DONE`、`ig_native` 當下執行成功轉 `SCHEDULED_ON_IG`）。
  3. **標籤合併規則**：保留顯式 `user_tags`（含座標 `x, y`），將 `photo_tag_handles` 中未重複者（不分大小寫）補預設 `x=0.5, y=0.5`；合併後單張上限 `<= 20`；套用規則：`photo_tag_scope="first"` 時**顯式 `user_tags` 與 `photo_tag_handles` 兩者合併清單皆僅套用至第 1 張**，`"all"` 套用至全部圖片。
  4. **官方主軌請求編碼契約（`https://graph.instagram.com/v22.0`）**：
     - **認證傳遞**：所有請求一律透過 HTTP Header `Authorization: Bearer {access_token}` 傳遞 Token（僅 Token 續期端點依 Meta 規格使用 Query Param `access_token`，且日誌遮蔽器同步遮蔽 Header 與 Query Param）。
     - **POST Body 編碼**：統一使用 `Content-Type: application/json`。欄位規則：若 `collaborator is None` 則**省略** `collaborators` 鍵（否則傳 `["<handle>"]`）；若該圖標籤列表為空則**省略** `user_tags` 鍵（否則傳 `[{"username": "<handle>", "x": 0.5, "y": 0.5}]`）。
     - **單圖**：`POST /{ig_user_id}/media`（`image_url`, `caption`, 選填 `collaborators`, 選填 `user_tags`）→ 輪詢 `GET /{creation_id}?fields=status_code,status`（每 3 秒最多 20 次；遇 `"FINISHED"` 繼續；遇 `"ERROR"` 或 `"EXPIRED"` 立即中止標記 `FAILED`）→ `POST /{ig_user_id}/media_publish`（`{"creation_id": creation_id}`）→ `GET /{media_id}?fields=id,permalink`。
     - **輪播（2..20 張）**：每張建子容器 `POST /{ig_user_id}/media`（`image_url`, `is_carousel_item: true`, 選填 `user_tags`）→ 逐一輪詢至 `"FINISHED"` → 建父容器 `POST /{ig_user_id}/media`（`media_type: "CAROUSEL"`, `children: [id1, id2, ...]`, `caption`, 選填 `collaborators`）→ 輪詢父容器 → `media_publish` → 查 `permalink`。
  5. **降級開關與 CDP 補位軌實作契約**：
     - `config/settings.yaml` 設定 `execution.allow_cdp_fallback: false`（預設關閉）；僅當為 `true` 且錯誤碼屬於 `{"GRAPH_API_UNAVAILABLE", "TEMP_STORAGE_UPLOAD_FAILED"}`（Graph API 當次即時重試 2 次仍失敗後，**立即降級至 CDP，不等待 3 次 `SCHEDULED` 退避**）允許轉交 Chrome CDP `:9222`。嚴禁對 `PAUSED_AUTH_REQUIRED`、`MOCK_STORAGE_NOT_PUBLISHABLE`、`VALIDATION_ERROR` 降級。
     - **CDP 發布 / `ig_native` 排程步驟契約**（經 `playwright.chromium.connect_over_cdp(settings.cdp.endpoint)`，所有 Selector 一律讀取 **`config/ig_selectors.yaml`**，步驟間插 `human_jitter(0.6, 1.5)`）：
       1. 開啟 `https://www.instagram.com/` 確認未觸發 §FR-05 登入/2FA/CAPTCHA 判定。
       2. 依 `selectors.create_button` 開啟建立對話框，透過 `selectors.file_input` 上傳 `media_paths`（免圖床直傳，單次 1..20 張）。
       3. 若 `photo_tags` 非空，於 `selectors.tag_input` 輸入無 `@` 之 handle 並選取精確匹配候選。
       4. 填入文案；`mention_mode="typeahead"` 時分段輸入 `@<handle>` 並等待下拉選單點擊精確匹配項目，`plain` 則純文字填入。
       5. 若 `collaborator` 非空，依 `selectors.collaborator_input` 輸入無 `@` 之 handle 選取。
       6. 若 `ig_native`：展開 `selectors.advanced_settings`、切換 `selectors.schedule_toggle`、於 `selectors.schedule_datetime` 填入 `schedule_at`（`Asia/Taipei`）並提交；確認 `selectors.publish_success_toast` 出現後轉 `SCHEDULED_ON_IG`（`ig_media_id=None`, `ig_permalink=None`）。
       7. 若立即發布（`cdp_fallback`）：點擊 `selectors.share_button` 提交，等待 `selectors.publish_success_toast`；若頁面未直接暴露貼文 URL，則 `ig_media_id=None`, `ig_permalink=None`。
- **輸入**：`PostPayload`、`ExecutionOptions`、`confirm_token: str`。
- **輸出**：`StageResult` 或 `PublishResult`（見 §4.7）。
- **驗收標準**：
  - `AC-25` `[正常]`：Given 呼叫 `stage_job(payload, options, fingerprint_sha256=fp)` 建立 `status == "PENDING_APPROVAL"` 之任務與 900 秒 `confirm_token`，When 於 TTL 內呼叫 `confirm_job(job_id, token)`（`schedule_mode="local_queue"`、`dry_run=False`），Then `approval_tokens.used_at_utc` 寫入時間戳記、`schedule_jobs.status` 更新為 `"SCHEDULED"`，且 `PublishResult.track_used is None`。
  - `AC-26` `[正常]`：Given 合法 3 張輪播 `PostPayload`（`photo_tag_scope="first"`、`photo_tag_handles=["demo_coser"]`、`collaborator="yaru_tsukumo"`）走官方主軌，When 發布且容器於第 2 次輪詢回傳 `FINISHED`，Then 所有請求帶 `Authorization: Bearer` Header 且 `Content-Type: application/json`，第 1 張子容器 JSON body 含 `user_tags=[{"username":"demo_coser","x":0.5,"y":0.5}]`、第 2/3 張子容器**不含** `user_tags` 鍵、父容器 JSON body 含 `media_type="CAROUSEL"`、`children`（3 ID）、`collaborators=["yaru_tsukumo"]` 且**不含** `user_tags` 鍵，最終呼叫 `media_publish` 並寫入 `publish_history`。
  - `AC-27` `[異常]`：Given 使用過、已逾 900 秒 TTL、或目標 `job_id` 之 `payload_sha256` 已被篡改不符之 `confirm_token`，When 呼叫 `confirm_job(job_id, token)`，Then 拋出 `DaruiError` 且任務狀態維持 `"PENDING_APPROVAL"`，錯誤碼分別為 `"TOKEN_ALREADY_USED"`、`"TOKEN_EXPIRED"` 或 `"TOKEN_PAYLOAD_MISMATCH"`。
  - `AC-28` `[異常]`：Given `LocalMockStorage` 且 `dry_run == False`，When 官方主軌執行發布，Then 拋出 `DaruiError(code="MOCK_STORAGE_NOT_PUBLISHABLE")`（即使 `allow_cdp_fallback=True` 亦不得降級）。

### FR-08：SQLite 排程狀態機、防重發帳本與 `launchd` 喚醒
- **描述**：單檔 SQLite（`.runtime/darui.db`，權限 `0o600`，`WAL`，`busy_timeout=5000`）含 5 張表（見 §4.5）。
  - **`schedule_jobs` 完整狀態轉移表**：

| 來源狀態 | 事件 / 動作 | 目標狀態 | 備註 |
| :--- | :--- | :--- | :--- |
| `(無)` | `stage` | `PENDING_APPROVAL` | 立即發布之 `scheduled_at_utc` 填當下 UTC。 |
| `PENDING_APPROVAL` | `confirm` (`local_queue`, `dry_run=False`) | `SCHEDULED` | 原子核銷 `confirm_token`。 |
| `PENDING_APPROVAL` | `confirm` (`dry_run=True`) | `DRY_RUN_DONE` | 當下同步演練，**不寫入** `publish_history`。 |
| `PENDING_APPROVAL` | `confirm` (`ig_native`, `dry_run=False`) | `RUNNING` → `SCHEDULED_ON_IG` | 進入 `RUNNING` 寫入 `lease_until_utc = now + 600s`；當下立即經 CDP 排程，成功寫 `publish_history`；若途中崩潰，由 `worker run-due` 獨立回收 SQL 標記 `FAILED`（`IG_NATIVE_CRASH_TIMEOUT`），絕不重搶重發。 |
| `SCHEDULED` / `RUNNING`(租約過期) | `worker run-due` 搶鎖 | `RUNNING` | 先執行 `UPDATE schedule_jobs SET status='FAILED', last_error_code='IG_NATIVE_CRASH_TIMEOUT', updated_at_utc=now WHERE schedule_mode='ig_native' AND status='RUNNING' AND lease_until_utc < now`；再以 `schedule_mode = 'local_queue' AND ((status='SCHEDULED' AND scheduled_at_utc <= now) OR (status='RUNNING' AND lease_until_utc < now))` 搶鎖並設 `lease_until_utc = now + 600s`。 |
| `RUNNING` | 發布成功 | `PUBLISHED` | 寫入 `publish_history`（`repost_seq` 遞增）。 |
| `RUNNING` | 缺原圖 | `FAILED_MEDIA_MISSING` | 不重試、不上傳。 |
| `RUNNING` | 遇 401/190/2FA/CAPTCHA | `PAUSED_AUTH_REQUIRED` | 停止重試，等待人工重授權。 |
| `RUNNING` | **可重試失敗**且 `retry_count < max_retries(3)` | `SCHEDULED` | 僅限 `schedule_mode='local_queue'`；`retry_count += 1`；`scheduled_at_utc = now + backoff`（300s / 900s / 1800s）。 |
| `RUNNING` | 失敗且 `retry_count >= 3` 或**不可重試** | `FAILED` | 停止自動重試。 |
| `SCHEDULED` / `PENDING_APPROVAL` | 使用者取消 | `CANCELLED` | 不再被 worker 搶鎖（`SCHEDULED_ON_IG` 須至 IG 官方介面取消）。 |
| `FAILED` / `FAILED_MEDIA_MISSING` / `PAUSED_AUTH_REQUIRED` / `CANCELLED` | 人工重試 | `PENDING_APPROVAL` | 重設 `retry_count = 0`，簽發新 `confirm_token`（`approval_tokens.expires_at_utc = now_utc + 900s`）；若為 `local_queue` 且原 `scheduled_at_utc < now_utc`，同步更新 `scheduled_at_utc`、`payload_json` 與 `payload_sha256` 為 `now_utc`；若為 `ig_native`，須由使用者重新指定符合 `+20m ~ +75d` 之 `scheduled_at_utc` 並重算 `payload_sha256`。 |

  - **錯誤可重試性分類表**：
    - **可重試（Retryable）**：HTTP `429`、`500`、`502`、`503`、`504`、網路連線逾時、`GRAPH_API_UNAVAILABLE`、`TEMP_STORAGE_UPLOAD_FAILED`。
    - **不可重試（Non-retryable）**：HTTP `400`、`403`、`404`、`MOCK_STORAGE_NOT_PUBLISHABLE`、`PREPARED_MEDIA_TOO_LARGE`、`VALIDATION_ERROR`、`INVALID_IMAGE_FILE`、`MEDIA_PATH_ESCAPE`、容器 `status_code` 為 `"ERROR"` 或 `"EXPIRED"`。
    - **授權暫停（Auth Pause）**：HTTP `401`、Meta error code `190`、CDP 偵測登入/2FA/CAPTCHA → `PAUSED_AUTH_REQUIRED`。

  - **`publish_history` 重發相容**：無 `fingerprint_sha256` `UNIQUE` 約束，改建一般索引；預設掃描發現歷史存在時標記 `already_posted=True` 阻擋建立草稿（回報 `ALREADY_POSTED`）；僅當 `ExecutionOptions.force_redraft == True` 才放行，再次寫入時 `repost_seq = MAX(repost_seq) + 1`。
  - **CLI 與 macOS `launchd`**：
    - `darui worker run-due`：每 300 秒由 `~/Library/LaunchAgents/com.daruiupdater.worker.plist` 喚醒；Exit Code 優先序 `2 > 1 > 0`（`2` 含 `PAUSED_AUTH_REQUIRED`、`1` 含 `FAILED`/`FAILED_MEDIA_MISSING`、`0` 全部成功或無到期任務）。
    - `darui auth refresh-token [--force]`：每 30 天由 `~/Library/LaunchAgents/com.daruiupdater.token-refresh.plist` 喚醒；未帶 `--force` 時僅當剩餘效期 `<= 30 天` 才執行續期；stdout/stderr 輸出至 `.runtime/logs/launchd_*.log`。
    - 其餘 CLI 子指令：`darui scan`、`darui verify <batch_id>`、`darui tui`、`darui launchd install`。
- **驗收標準**：
  - `AC-29` `[正常]`：Given 初始化 `.runtime/darui.db`，When 檢查檔案與資料表，Then POSIX 權限為 `0o600`、PRAGMA `journal_mode == "wal"`，且含 5 張資料表與 `idx_publish_history_fp`。
  - `AC-30` `[正常]`：Given 批次 A（圖檔順序 `[a, b, c]`）已發布寫入 `publish_history`（`repost_seq == 1`），When 掃描圖檔順序 `[c, a, b]` 之同內容批次，Then 計算出相同 `fingerprint_sha256` 並標記 `already_posted == True`；若以 `force_redraft=True` 再次發布成功，Then 新增第 2 筆紀錄且 `repost_seq == 2`（不觸發 `IntegrityError`）。
  - `AC-31` `[正常]`：Given 1 筆 `SCHEDULED`（`scheduled_at_utc <= now`）與 1 筆租約已過期之 `RUNNING`（`lease_until_utc < now`）任務，When 執行 `darui worker run-due`，Then 兩者皆被原子搶占執行，成功後轉為 `PUBLISHED` 並寫入 `publish_history`。
  - `AC-32` `[異常]`：Given `schedule_mode == "ig_native"` 且 `schedule_at` 為 `+10 分鐘` 或 `+76 天`，When 呼叫 `stage_job(..., now=now)`，Then 拋出 `DaruiError(code="IG_NATIVE_SCHEDULE_OUT_OF_RANGE")`，不寫入 `schedule_jobs`。
  - `AC-33` `[異常]`：Given 到期任務之 `media_inbox/` 原圖遺失，When `worker run-due` 執行，Then 狀態轉為 `"FAILED_MEDIA_MISSING"`，不上傳亦不呼叫 API。

### FR-09：安全護欄與 Token 生命週期管理
- **描述**：
  - **`DomainGuard`**：僅適用於外部 HTTP/HTTPS 請求（`httpx` 預設關閉自動跟隨或每次 redirect 皆重新經過 `DomainGuard` 驗證）；**明確排除本機 Chrome DevTools 連線 `http://127.0.0.1:9222` 與 `http://localhost:9222`**（由 `cdp.endpoint` 白名單驗證）。外部請求僅允許 `https://`（禁 `http://` 與 URL 內嵌帳密），精確網域白名單（禁萬用字元子網域）：`graph.instagram.com`、`graph.facebook.com`、`www.instagram.com`、`i.instagram.com`、`api.bgm.tv`、`zh.wikipedia.org`、`zh.moegirl.org.cn`；`mock.local.invalid` 僅於 `DomainGuard.check(url, dry_run=True)` 時放行。
  - **`MediaGuard`**：限縮 `media_inbox/` 內實體檔案、禁 `..` 與逃逸 symlink、單檔 `<= 104857600` bytes。
  - **`human_jitter(0.6, 1.5)`**：僅套用於 Chrome CDP `:9222` 互動步驟之間。
  - **Token 管理**：`.runtime/ig_api_token.json`（Schema 見 §4.6，權限 `0o600`）；剩餘效期 `<= 14 天` 時於 Health View 觸發 `TOKEN_EXPIRING_SOON` 警示；續期呼叫 `GET https://graph.instagram.com/refresh_access_token?grant_type=ig_refresh_token&access_token={token}`，以 `flock` + `tempfile` + `os.replace` 原子覆寫並維持 `0o600`；所有日誌與例外濾鏡強制同時遮蔽 Header Bearer Token 與 URL Query Param `access_token=` 值。
- **驗收標準**：
  - `AC-34` `[正常]`：Given `.runtime/ig_api_token.json` 權限為 `0o600` 且剩餘效期 45 天，When 執行 `darui auth refresh-token --force`，Then 呼叫 `graph.instagram.com/refresh_access_token` 並原子更新檔案維持 `0o600`，且 stdout/log 中完全不包含原始 Token 字串。
  - `AC-35` `[異常]`：Given URL 為 `https://user:pass@graph.instagram.com/me`、`http://graph.instagram.com/me` 或 `https://evil.example.com/api`，When 通過 `DomainGuard`，Then 拋出 `DaruiError`，錯誤碼分別為 `"URL_CREDENTIAL_FORBIDDEN"`、`"INSECURE_SCHEME_FORBIDDEN"` 或 `"DOMAIN_NOT_ALLOWED"`。

### FR-10：Textual 4 視圖終端機介面（TUI）
- **描述**：全鍵盤 Textual 應用，含 4 個核心視圖：
  1. **Inbox & Drafts（主畫面）**：左欄批次清單（`[x]` 已發、`[!]` 缺欄/阻擋、`[~]` >10 張黃燈）；右欄編輯表單（即時 Pydantic 紅綠燈）、作品/角色欄 300ms Debounce Wiki/Bangumi 建議選單、底部 Jinja2 即時預覽；快捷鍵 `[S]` 開 IG 搜尋彈窗、`[E]` 編輯當前批次欄位、`[V]` 手動重跑 `FR-02`–`FR-04` 校驗並刷新報告、`[P]` 執行 `stage` 產生核可 Token 彈窗、`[Q]` 佇列頁、`[H]` 健康頁、`[?]` 快捷鍵說明。
  2. **IG Search Modal（`[S]`）**：輸入關鍵字、顯示來源標籤（`local_memory` / `official_api` / `cdp_xhr` / `cdp_dom`）與分數、`Enter` 回填 `coser_handle`（不含 `@`）並可勾選一鍵記憶至 `known_handles.local.yaml`（`0o600` + `flock`）。
  3. **Schedule Queue & History（`[Q]`）**：顯示 `schedule_jobs`（含 `SCHEDULED_ON_IG`）與 `publish_history`（含 `repost_seq`），支援取消與人工重試（轉 `PENDING_APPROVAL`）。
  4. **Health & Auth（`[H]`）**：顯示 Token 剩餘天數、是否已啟用選配 L2 Business Discovery、`TempMediaStorage` 狀態、CDP `:9222` 連線與登入態、依 `config/ig_selectors.yaml` 的 `health_probe_keys` 逐項回報 Selector 探測燈號、`launchd` plist 安裝狀態。
- **驗收標準**：
  - `AC-36` `[正常]`：Given 使用者於主畫面按 `S` 開啟 IG Search Modal、選取候選項目並勾選記憶，When 按 `Enter` 確認，Then 草稿 `.runtime/drafts/<sha256_prefix12(batch_id)>.json`（`0o600`，避免中文與 `/` 碰撞）之 `coser_handle` 更新為不含 `@` 之值，且 `known_handles.local.yaml` 新增對應別名且權限為 `0o600`。
  - `AC-37` `[正常]`：Given 於 pytest 注入可控時鐘/monkeypatch timer 搭配 `Textual Pilot`，模擬已有 1 筆查詢進行中（Mock 延遲 600ms）且使用者接著連續按鍵 4 次（間隔 80ms），When 推進時鐘至最後一次輸入後 300ms，Then `@work(exclusive=True)` 已取消先前進行中的任務，且這 4 次連續輸入僅合併送出 1 次有效外部併發查詢。
  - `AC-38` `[異常]`：Given 主畫面當前批次存在阻擋級驗證錯誤（例：缺 `coser_handle` 或漏 `#cwt74`），When 使用者按 `P`（Stage），Then 停留在主畫面並以紅燈列出 `VerificationReport.blocking_errors`（以及 Pydantic `ValidationErrorEnvelope.errors`），且 SQLite `approval_tokens` 與 `schedule_jobs` 新增筆數均為 `0`。

---

## 3. 非功能需求（NFR）與核心模組清單

| 編號 | 類別 | 量化指標與單位 | 驗證方式 |
| :--- | :--- | :--- | :--- |
| `NFR-01` | 效能（離線掃描） | 掃描 `media_inbox/` 內 20 批次、合計 200 張圖片並完成 EXIF 脫敏讀取，耗時 `<= 3000 ms`（SSD 本地環境）。 | `pytest` 基準計時測試 |
| `NFR-02` | 效能（L1 搜尋） | L1 本機記憶庫查詢回應時間 P95 `<= 50 ms`（1,000 筆別名規模）。 | `pytest` 基準計時測試 |
| `NFR-03` | 效能（外部搜尋） | 外部 `httpx` 請求單次逾時上限 `5000 ms`；TUI Debounce 延遲固定 `300 ms`。 | Mock 延遲測試 |
| `NFR-04` | 安全性（檔案權限） | `.runtime/darui.db`、`.runtime/ig_api_token.json`、`config/known_handles.local.yaml`、`.runtime/drafts/*` 之 POSIX 權限一律 `0o600`；`batch_meta.yaml` 上限 `65536 bytes`；原始媒體檔上限 `104857600 bytes`（100 MB）。 | 單元測試檢查 `stat.S_IMODE` |
| `NFR-05` | 安全性（零憑證洩漏） | 全系統日誌與例外訊息中 Token 明文出現次數 `== 0`；EXIF 輸出與轉檔後 JPEG 中 GPS 標籤數 `== 0`。 | 日誌與 EXIF 斷言測試 |
| `NFR-06` | 穩定性（媒體唯讀） | 所有掃描、驗證、轉檔與發布測試執行前後，`media_inbox/` 內所有原始檔案 SHA-256 異動筆數 `== 0`。 | 雜湊快照前後比對 |
| `NFR-07` | 可維護性（測試覆蓋率） | 全域行覆蓋率 `>= 80%`；核心模組清單行覆蓋率 `>= 90%`（供階段 3B `gates.yml` 使用）。 | `pytest --cov` |
| `NFR-08` | 平台與執行環境 | 支援 Python `>= 3.11`、macOS `>= 13`（`launchd` 與 `fcntl.flock`）；相依套件明定 `playwright` 與 `pillow-heif`；無本地 LLM 進程，空閒常駐記憶體 `<= 150 MB`（不含外部 Chrome）。 | 環境檢查與 `ps` 抽測 |

### 核心模組清單（階段 3B 覆蓋率門檻 ≥ 90%）
1. `src/darui/core/schemas.py`
2. `src/darui/core/guards.py`
3. `src/darui/core/templates.py`
4. `src/darui/core/verifier.py`
5. `src/darui/core/exif_reader.py`
6. `src/darui/core/inbox_scanner.py`
7. `src/darui/core/media_prep.py`
8. `src/darui/storage/db.py`
9. `src/darui/storage/approvals.py`
10. `src/darui/execution/router.py`

---

## 4. 嚴格參數與資料契約

### 4.1 `PostPayload` 與 `ExecutionOptions`（`ConfigDict(strict=True, extra="forbid")`）

| 模型 / 欄位 | 型別 / 允許值 | 正則 / 邊界 / 跨欄規則 | 預設值 |
| :--- | :--- | :--- | :--- |
| `PostPayload.template_id` | `str` | 須對應 `templates/*.yaml` 已註冊 ID | `"ig_cosplay_event_v1"` |
| `PostPayload.coser_handle` | `str` | `^[A-Za-z0-9._]{1,30}$`，禁 `..`、禁結尾 `.`、禁前導 `@` | 必填（發佈前不可空） |
| `PostPayload.collaborator` | `str \| None` | 同 Handle 規則；顯式 `""` 或 `None` 關閉協作者 | `"yaru_tsukumo"` |
| `PostPayload.photo_tag_handles` | `list[str]` | 同 Handle 規則；與 `user_tags` 合併去重後單張上限 `<= 20` | `[]` |
| `PostPayload.photo_tag_scope` | `Literal["first", "all"]` | 僅限列舉值 | `"first"` |
| `PostPayload.year` | `int` | `1900 <= year <= 2100`；嚴格拒收 `bool` 與 `str` | 必填 |
| `PostPayload.month_abbr` | `str` | 白名單：`Jan.`、`Feb.`、`Mar.`、`Apr.`、`May`、`June`、`July`、`Aug.`、`Sept`、`Oct.`、`Nov.`、`Dec.`（對齊既有文案慣例） | 必填 |
| `PostPayload.day` | `int` | `1 <= day <= 31`，且 `(year, month, day)` 必通過 `datetime.date()` 實曆日檢查 | 必填 |
| `PostPayload.event_code` | `str` | `^[A-Za-z]{1,8}[0-9]{1,4}$` | 必填 |
| `PostPayload.day_num` | `int` | `day_num >= 1`；嚴格拒收 `bool` | 必填 |
| `PostPayload.work_name` | `str \| None` | 去前後空白後長度 `0..120`；不得含 `{` 或 `}` | `None` |
| `PostPayload.character_name` | `str \| None` | 去前後空白後長度 `0..120`；不得含 `{` 或 `}` | `None` |
| `PostPayload.extra_hashtags` | `list[str]` | 入口自動補 `#`；合併範本預設標籤去重後總數 `1..30` | `[]` |
| `PostPayload.mentions` | `list[str]` | 同 Handle 規則；數量 `<= 20`（不計入 `coser_handle`） | `[]` |
| `PostPayload.hashtag_placement` | `Literal["block", "inline"]` | `block` 以 `\n\n` 接於文末；`inline` 渲染至 `{{ hashtags_inline }}` | `"block"` |
| `PostPayload.mention_mode` | `Literal["typeahead", "plain"]` | `typeahead` 僅於 CDP 軌執行選單綁定 | `"typeahead"` |
| `PostPayload.media_paths` | `list[Path]` | 數量 **`1..20`**（`11..20` 顯示 `carousel_over_10_warning`）；副檔名限 `.jpg/.jpeg/.png/.webp/.heic`；限 `media_inbox/` 內；單檔 `0 < size <= 104857600` bytes | 必填 |
| `PostPayload.aspect_ratio` | `Literal["original", "1:1", "4:5", "16:9"]` | 非 `"original"` 採置中裁切（Center Crop） | `"original"` |
| `PostPayload.user_tags` | `list[UserTag]` | `{username: str, x: float, y: float}`；`0.0 <= x <= 1.0` 且 `0.0 <= y <= 1.0` | `[]` |
| `PostPayload.schedule_mode` | `Literal["local_queue", "ig_native"]` | 預設 `"local_queue"` | `"local_queue"` |
| `PostPayload.schedule_at` | `str \| None` | ISO-8601 格式（無時區視 `Asia/Taipei`）；動態時間窗口（`> now`、`ig_native` 限 `+20m ~ +75d`）僅於入口與 `stage_job(..., now=...)` 檢查，DB 反序列化不重驗 | `None`（立即發布） |
| `PostPayload.schedule_start` | `str \| None` | 與 `schedule_interval_hours` 必成對；不可與 `schedule_at` 併存 | `None` |
| `PostPayload.schedule_interval_hours` | `float \| None` | `math.isfinite(x) and x > 0`；拒收 `bool` | `None` |
| `ExecutionOptions.force_redraft` | `bool` | 允許重發已存在 `publish_history` 之批次 | `False` |
| `ExecutionOptions.exif_override_reason` | `str \| None` | 非空字串時將 `EXIF_DATE_DIFF_EXCEEDED` 降級為 warning | `None` |
| `ExecutionOptions.dry_run` | `bool` | 為 `True` 時允許使用 `LocalMockStorage` 並略過真實發布 API | `False` |
| `ExecutionOptions.execution_mode` | `Literal["official_api", "cdp_fallback", "ig_native"]` | 指定執行軌道 | `"official_api"` |

### 4.2 `batch_meta.yaml` 白名單（16 鍵，單檔 ≤ 64 KB，`yaml.safe_load`）
`template_id`、`coser_handle`、`year`、`month_abbr`、`day`、`event_code`、`day_num`、`extra_hashtags`、`collaborator`、`photo_tag_handle`、`photo_tag_scope`、`aspect_ratio`、`schedule_mode`、`schedule_at`、`schedule_start`、`schedule_interval_hours`。

> `photo_tag_handle`（`str | list[str] | None`）載入後正規化為 `photo_tag_handles: list[str]`。未列於此 16 鍵之欄位（含 `work_name`、`character_name`）視為未知鍵，一律回報 `UNKNOWN_META_KEY`。

### 4.3 統一錯誤傳遞契約與驗證錯誤信封（JSON）

- **全系統錯誤傳遞規則**：
  1. **驗證與入口函式**（`PostPayload`、`ExecutionOptions`、`stage_job`、`confirm_job`、`prepare_media`、`DomainGuard`、`MediaGuard`、`templates`）：違規時一律**拋出** `DaruiValidationError(envelope: ValidationErrorEnvelope)` 或 `DaruiError(code: str, field: str | None, message: str)`；CLI 與 TUI 邊界捕捉後序列化為下方 JSON 信封。
  2. **批次掃描**（`discover_inbox_batches`）：遇單批錯誤（如 `AC-05` `batch_meta.yaml` 未知鍵）**不中斷整體掃描**，寫入 `InboxBatch.errors`（含 `field`、`code`、`message`、`expected_format`）並設 `is_blocked = True`。
  3. **執行結果物件**（`PublishResult`）：供 `worker run-due` 與狀態查詢使用，包含選填 `error_code` 與 `error_message` 欄位。

```json
{
  "status": "validation_error",
  "errors": [
    {
      "field": "coser_handle",
      "code": "INVALID_FORMAT",
      "message": "Handle 不可包含前導 '@' 或連續 '.'",
      "expected_format": "^[A-Za-z0-9._]{1,30}$ (no '..', no trailing '.')"
    }
  ]
}
```

- 跨欄位與字元錯誤之 `field`/`code` 映射：`schedule_at` 與 `schedule_start` 併存 → `field="schedule_at", code="CONFLICTING_SCHEDULE_FIELDS"`；成對欄位缺一 → `field="schedule_interval_hours", code="INCOMPLETE_SCHEDULE_PAIR"`；`work_name`/`character_name` 含 `{` 或 `}` → `code="INVALID_TEMPLATE_CHAR"`；未知鍵 → `code="UNKNOWN_META_KEY"`；型別錯誤（含 `bool` 偽裝 `int`）→ `code="INVALID_TYPE"`；缺少必填 → `code="FIELD_REQUIRED"`；越界 → `code="OUT_OF_RANGE"`。

### 4.4 `TempMediaStorage` Protocol 介面

```python
class TempMediaStorage(Protocol):
    async def upload(self, local_path: Path, object_key: str) -> TempUploadResult: ...
    async def delete(self, object_key: str) -> None: ...
    async def health_check(self) -> StorageHealth: ...
```

### 4.5 SQLite 資料表結構（`.runtime/darui.db`，權限 `0o600`）

```sql
CREATE TABLE IF NOT EXISTS schedule_jobs (
    job_id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL,
    fingerprint_sha256 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    execution_options_json TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    schedule_mode TEXT NOT NULL CHECK(schedule_mode IN ('local_queue', 'ig_native')),
    scheduled_at_utc TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN (
        'PENDING_APPROVAL','SCHEDULED','SCHEDULED_ON_IG','DRY_RUN_DONE','RUNNING',
        'PUBLISHED','FAILED','FAILED_MEDIA_MISSING','PAUSED_AUTH_REQUIRED','CANCELLED'
    )),
    lease_until_utc TEXT,
    track_used TEXT,
    ig_media_id TEXT,
    ig_permalink TEXT,
    retry_count INTEGER NOT NULL DEFAULT 0,
    max_retries INTEGER NOT NULL DEFAULT 3,
    last_error_code TEXT,
    last_error_message TEXT,
    created_at_utc TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS publish_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fingerprint_sha256 TEXT NOT NULL,
    repost_seq INTEGER NOT NULL DEFAULT 1,
    job_id TEXT NOT NULL,
    batch_id TEXT NOT NULL,
    coser_handle TEXT NOT NULL,
    event_code TEXT NOT NULL,
    ig_media_id TEXT,
    ig_permalink TEXT,
    published_at_utc TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_publish_history_fp ON publish_history(fingerprint_sha256);

CREATE TABLE IF NOT EXISTS approval_tokens (
    token_sha256 TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES schedule_jobs(job_id) ON DELETE CASCADE,
    payload_sha256 TEXT NOT NULL,
    expires_at_utc TEXT NOT NULL,
    used_at_utc TEXT,
    created_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS search_cache (
    cache_key TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    results_json TEXT NOT NULL,
    expires_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS media_staging_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL REFERENCES schedule_jobs(job_id) ON DELETE CASCADE,
    storage_backend TEXT NOT NULL,
    object_key TEXT NOT NULL,
    public_url TEXT NOT NULL,
    uploaded_at_utc TEXT NOT NULL,
    deleted_at_utc TEXT,
    cleanup_error TEXT
);
```

### 4.6 外部設定 / 範本 / 憑證檔 Schema

**1. `config/events_calendar.yaml`**
```yaml
exif_max_day_diff: 1
events:
  CWT74:
    aliases: ["cwt74", "cwt_74"]
    days:
      1: "2026-12-12"
      2: "2026-12-13"
  FF47:
    aliases: ["ff47"]
    days:
      1: "2026-08-21"
```

**2. `config/known_handles.local.yaml`（權限 `0o600`）**
```yaml
handles:
  - handle: "yite_cos"
    aliases: ["乙醚", "yite"]
    default_hashtags: []
    updated_at_utc: "2026-12-25T12:00:00Z"
work_character_history:
  works: ["葬送的芙莉蓮"]
  characters: ["芙莉蓮"]
```

**3. `templates/ig_cosplay_event_v1.yaml`**
```yaml
template_id: "ig_cosplay_event_v1"
required_fields: ["coser_handle", "year", "month_abbr", "day", "event_code", "day_num"]
optional_fields: ["work_name", "character_name", "extra_hashtags", "mentions"]
default_hashtags: ["#cosplay", "#コスプレ", "#{{ event_code_lower }}"]
body_block: |
  {{ year }} {{ month_abbr }} {{ day }} {{ event_code }} Day{{ day_num }}{% if work_name or character_name %}
  {% if work_name %}{{ work_name }}{% endif %}{% if work_name and character_name %} / {% endif %}{% if character_name %}{{ character_name }}{% endif %}{% endif %}
  In Frame: @{{ coser_handle }}{% if mentions %} {{ mentions_inline }}{% endif %}
body_inline: |
  {{ year }} {{ month_abbr }} {{ day }} {{ event_code }} Day{{ day_num }}{% if work_name %} {{ work_name }}{% if character_name %} / {{ character_name }}{% endif %}{% endif %} In Frame: @{{ coser_handle }}{% if mentions %} {{ mentions_inline }}{% endif %} {{ hashtags_inline }}
```

**4. `.runtime/ig_api_token.json`（權限 `0o600`）**
```json
{
  "access_token": "<INSTAGRAM_LONG_LIVED_TOKEN>",
  "ig_user_id": "<IG_USER_ID>",
  "expires_at_utc": "2027-02-23T12:00:00Z",
  "fb_graph_token": null,
  "fb_ig_user_id": null
}
```

**5. `config/settings.yaml`（啟用 Pydantic `extra="forbid"`；缺檔時全部套用下列預設值）**
```yaml
paths:
  inbox_dir: "media_inbox"
  runtime_dir: ".runtime"
  calendar_path: "config/events_calendar.yaml"
  known_handles_path: "config/known_handles.local.yaml"
  selectors_path: "config/ig_selectors.yaml"
  templates_dir: "templates"
search:
  enable_business_discovery: false
  external_timeout_ms: 5000
  cache_ttl_seconds: 900
  l1_min_score: 0.70
cdp:
  endpoint: "http://127.0.0.1:9222"
  search_timeout_ms: 5000
execution:
  storage_backend: "local_mock"
  allow_cdp_fallback: false
  token_expiring_warn_days: 14
  token_refresh_threshold_days: 30
```

> SQLite 連線初始化時強制執行 `PRAGMA foreign_keys = ON; PRAGMA journal_mode = WAL; PRAGMA busy_timeout = 5000;`。

**6. `config/ig_selectors.yaml`（階段 2 自 `local-agent-up/src/platforms/instagram.py` 移植既有 EN/ZH-TW/JA Selector）**
```yaml
locales: ["en", "zh-TW", "ja"]
health_probe_keys: ["search_input", "create_button", "profile_not_found_texts"]
selectors:
  search_input:
    - 'input[aria-label="Search input"]'
    - 'input[aria-label="搜尋輸入"]'
    - 'input[aria-label="検索入力"]'
  search_result_items:
    - 'div[role="none"] a[href^="/"]'
  create_button:
    - 'svg[aria-label="New post"]'
    - 'svg[aria-label="新貼文"]'
    - 'svg[aria-label="新規投稿"]'
  file_input:
    - 'input[type="file"]'
  tag_input:
    - 'input[placeholder*="Search"]'
    - 'input[placeholder*="搜尋"]'
    - 'input[placeholder*="検索"]'
  collaborator_input:
    - 'input[name="collaborator"]'
    - 'input[placeholder*="Add collaborators"]'
    - 'input[placeholder*="新增協作者"]'
  advanced_settings:
    - 'button:has-text("Advanced settings")'
    - 'button:has-text("進階設定")'
  schedule_toggle:
    - 'input[type="checkbox"][aria-label*="Schedule"]'
    - 'input[type="checkbox"][aria-label*="排程"]'
  schedule_datetime:
    - 'input[type="date"]'
    - 'input[type="time"]'
  share_button:
    - 'div[role="button"]:has-text("Share")'
    - 'div[role="button"]:has-text("分享")'
    - 'div[role="button"]:has-text("シェア")'
  publish_success_toast:
    - 'text="Your post has been shared."'
    - 'text="已分享你的貼文。"'
    - 'text="投稿がシェアされました。"'
  profile_not_found_texts:
    - "Sorry, this page isn't available."
    - "很抱歉，此頁面無法使用。"
    - "このページはご利用いただけません。"
```

### 4.7 核心模組回傳結構定義（Dataclass / Pydantic）
- `ExifSummary`：`shot_date: date | None`、`shot_date_min: date | None`、`shot_date_max: date | None`、`per_file_dates: dict[str, date | None]`、`orientations: set[Literal["portrait", "landscape", "square"]]`。
- `InboxBatch`：`batch_id: str`、`media_paths: list[Path]`、`fingerprint_sha256: str`、`exif_summary: ExifSummary`、`query_tokens: list[str]`、`warnings: list[str]`、`errors: list[dict[str, str]]`、`merged_fields: dict[str, Any]`、`already_posted: bool`、`required_prompts: list[str]`、`is_blocked: bool`。
- `ScanReport`：`batches: list[InboxBatch]`、`empty_batches: list[str]`、`root_files_ignored: list[Path]`、`depth_exceeded_ignored: list[Path]`。
- `RenderedCaption`：`text: str`、`char_count: int`、`normalized_hashtags: list[str]`、`mentions: list[str]`（不含 `@`）、`mention_segments: list[tuple[Literal["text", "mention"], str]]`（`mention` 段含 `@`）。
- `VerificationCheck` / `VerificationIssue`：`code: str`、`field: str | None`、`message: str`、`severity: Literal["error", "warning"]`。
- `VerificationReport`：`passed: bool`、`checks: list[VerificationCheck]`、`blocking_errors: list[VerificationIssue]`、`warnings: list[VerificationIssue]`。
- `SearchItem`：`value: str`、`label: str`、`source: Literal["local_memory", "official_api", "cdp_xhr", "cdp_dom", "bangumi", "wiki", "moegirl"]`、`score: float`（`0.0..1.0`）、`needs_confirm: bool`、`meta: dict[str, Any]`。
- `SearchResponse`：`status: Literal["ok", "auth_required", "error"]`、`items: list[SearchItem]`、`warnings: list[str]`、`degraded_sources: list[str]`、`screenshot_path: Path | None`。
- `PreparedMedia`：`source_path: Path`、`prepared_path: Path`、`width: int`、`height: int`、`size_bytes: int`、`sha256: str`。
- `PrepareMediaResult`：`items: list[PreparedMedia]`、`warnings: list[str]`。
- `TempUploadResult`：`object_key: str`、`public_url: str`、`storage_backend: str`、`cleanup_status: Literal["pending", "deleted", "failed"]`。
- `StorageHealth`：`backend: str`、`ok: bool`、`publishable: bool`、`detail: str`。
- `StageResult`：`job_id: str`、`confirm_token: str`、`payload_sha256: str`、`expires_at_utc: str`、`preview_caption: str`。
- `PublishResult`：`job_id: str`、`status: Literal["SCHEDULED", "SCHEDULED_ON_IG", "DRY_RUN_DONE", "PUBLISHED", "FAILED", "FAILED_MEDIA_MISSING", "PAUSED_AUTH_REQUIRED"]`、`track_used: str | None`、`ig_media_id: str | None`、`ig_permalink: str | None`、`error_code: str | None = None`、`error_message: str | None = None`。

---

## 5. 7 類邊界情境表（EC-xx）

| FR | 空值 | 極大值 | 非法格式 | 網路逾時 | 資料遺失 | 併發衝突 | 權限不足 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **FR-01** 收件匣掃描 | `EC-01`: 空目錄或無支援圖片 → 標記 `empty_batch` 並略過，不拋錯。 | `EC-02`: 批次圖片數 > 20 或 `batch_meta.yaml` > 65536 bytes → 拒絕並回報 `EXCEEDS_CAROUSEL_LIMIT` / `META_FILE_TOO_LARGE`。 | `EC-03`: 損壞 YAML、未知白名單鍵或影片檔 `.mp4/.mov` → 拒絕並回報 `INVALID_YAML` / `UNKNOWN_META_KEY` / `UNSUPPORTED_MEDIA_FORMAT`。 | N/A：純本地檔案系統掃描，無網路呼叫。 | `EC-04`: `media_inbox/` 不存在 → 回報 `INBOX_NOT_FOUND` 錯誤，不靜默回傳空清單。 | `EC-05`: 掃描期間圖檔被移除 → 捕獲 `FileNotFoundError`，單批標記 `SCAN_MEDIA_MISSING` 並繼續掃描其餘批次。 | `EC-06`: 目錄或檔案無讀取權限 → 記錄 `MEDIA_PERMISSION_DENIED` 並略過該項目。 |
| **FR-02** 嚴格校驗 | `EC-07`: 必填欄位為 `None` / `""` / 全空白 → 拒絕並回報 `FIELD_REQUIRED`。 | `EC-08`: 字串超長（`work_name` > 120）或數值越界（`year=2101`） → 拒絕並回報 `OUT_OF_RANGE`。 | `EC-09`: `bool` 偽裝 `int`、YAML 含 `@`、非法實曆日、未知欄位、雙值衝突 → 拒絕並回報對應 `code`。 | N/A：純記憶體驗證，無網路呼叫。 | `EC-10`: `template_id` 對應 YAML 不存在 → 拒絕並回報 `TEMPLATE_NOT_FOUND`。 | N/A：純無狀態 Pydantic 驗證函式，無共享寫入狀態。 | N/A：純記憶體驗證，無系統權限存取。 |
| **FR-03** Jinja2 文案 | `EC-11`: 合併後 Hashtag 總數 0 → 拒絕並回報 `HASHTAG_COUNT_OUT_OF_RANGE`。 | `EC-12`: 文案 2201 字元、Hashtag 31 個、`mentions` 21 個 → 拒絕並回報對應超限錯誤碼。 | `EC-13`: 渲染結果含 `{` 或 `}` 或語法錯誤 → 拒絕並回報 `UNRESOLVED_TEMPLATE_BRACE` / `TEMPLATE_SYNTAX_ERROR`。 | N/A：本地範本渲染，無網路呼叫。 | `EC-14`: 範本檔遺失 → 拒絕並回報 `TEMPLATE_NOT_FOUND`。 | N/A：每次渲染建立獨立輸出物件。 | `EC-15`: 範本目錄無讀取權限 → 拒絕並回報 `TEMPLATE_PERMISSION_DENIED`。 |
| **FR-04** 場次日曆校驗 | `EC-16`: `events_calendar.yaml` 無該場次 → 回傳 warning `EVENT_NOT_IN_CALENDAR`。 | `EC-17`: 任一張照片 EXIF 拍攝日誤差 > `exif_max_day_diff`（預設 1 天） → 阻擋 `EXIF_DATE_DIFF_EXCEEDED`（填 `exif_override_reason` 可降 warning）。 | `EC-18`: `events_calendar.yaml` 日期格式錯誤 → 拒絕載入回報 `INVALID_CALENDAR_FORMAT`。 | `EC-19`: 線上 Handle 驗證（CDP）逾時 5 秒 → 重試 1 次（間隔 1 秒），仍失敗降級 `handle_verify_skipped` warning。 | `EC-20`: `events_calendar.yaml` 遺失 → 拒絕校驗回報 `CALENDAR_FILE_MISSING`。 | N/A：日曆檔與 EXIF 皆唯讀存取。 | `EC-21`: `events_calendar.yaml` 無讀取權限 → 拒絕校驗回報 `CALENDAR_PERMISSION_DENIED`。 |
| **FR-05** 複合搜尋 | `EC-22`: `query` 為空或全空白 → 立即回傳 `items=[]`，零遠端請求。 | `EC-23`: `query` 長度 > 100 → 截斷至 100 字元並附加 warning `QUERY_TRUNCATED`。 | `EC-24`: XHR JSON 異動或外部非預期格式 → L3 降級 DOM Search Drawer；外部來源記入 `degraded_sources`。 | `EC-25`: 外部 API 逾時 5 秒或 HTTP 5xx → 不重試直接降級並記 `degraded_sources`；`CancelledError` 強制向上傳遞。 | `EC-26`: `known_handles.local.yaml` 不存在 → 視為空記憶庫回傳 L1 `[]`，寫入時以 `0o600` 建立。 | `EC-27`: 併發寫入 `known_handles.local.yaml` → `fcntl.flock` + `tempfile` + `os.replace` 原子更新。 | `EC-28`: L3 遇登入/2FA/CAPTCHA → 截圖停止回報 `auth_required`；記憶庫無寫入權回報 `MEMORY_PERMISSION_DENIED`。 |
| **FR-06** 轉檔與暫存 | `EC-29`: `media_paths` 為空陣列 → 拒絕回報 `EMPTY_MEDIA_LIST`。 | `EC-30`: 原檔 > 100 MB 或轉檔縮至 1080px/品質 60 仍 > 8 MB → 拒絕回報 `MEDIA_FILE_TOO_LARGE` / `PREPARED_MEDIA_TOO_LARGE`。 | `EC-31`: 毀損圖檔或偽裝副檔名 → 拒絕回報 `INVALID_IMAGE_FILE`。 | `EC-32`: 暫存上傳逾時 15 秒 → 重試 2 次（退避 2s / 4s），仍失敗則拒絕並於 `finally` 呼叫 `delete()`。 | `EC-33`: 轉檔前原檔已刪除 → 拒絕回報 `FAILED_MEDIA_MISSING`。 | `EC-34`: 同 `job_id` 併發轉檔 → `pid` 臨時子目錄完成後原子切換。 | `EC-35`: 路徑含 `..` / 逃逸 symlink / 無讀取權限 → 拒絕回報 `MEDIA_PATH_ESCAPE` / `MEDIA_PERMISSION_DENIED`。 |
| **FR-07** 核可與路由 | `EC-36`: `confirm_token` 為空或 `None` → 拒絕回報 `TOKEN_REQUIRED`。 | `EC-37`: 合併後單張 `user_tags` 超過 20 個 → 拒絕回報 `USER_TAG_LIMIT_EXCEEDED`。 | `EC-38`: 座標越界或非 `dry_run` 使用 `LocalMockStorage` → 拒絕回報 `INVALID_TAG_COORD` / `MOCK_STORAGE_NOT_PUBLISHABLE`（禁止降級）。 | `EC-39`: Graph API 單次逾時 15 秒 → 重試 2 次（2s / 4s）；輪詢達 20 次×3 秒未 `FINISHED` → 標記 `FAILED` 並執行 `delete()`。 | `EC-40`: 核可前 `approval_tokens` 或 `schedule_jobs` 紀錄遺失 → 拒絕回報 `TOKEN_NOT_FOUND`。 | `EC-41`: 同 token 併發 `confirm` → `BEGIN IMMEDIATE` + `UPDATE ... WHERE used_at_utc IS NULL` 僅 1 次成功。 | `EC-42`: API 回傳 401/190 或 CDP 遇登入/2FA/CAPTCHA → 狀態轉 `PAUSED_AUTH_REQUIRED`，嚴禁降級或繞過。 |
| **FR-08** SQLite 與排程 | `EC-43`: 無到期或租約過期任務 → `worker run-due` 回傳 Exit Code `0`。 | `EC-44`: `ig_native` > `+75 天` 或間隔 hours 非有限正數 → 拒絕回報 `IG_NATIVE_SCHEDULE_OUT_OF_RANGE` / `INVALID_INTERVAL`。 | `EC-45`: SQLite 損毀（`DatabaseError`） → 備份為 `darui.db.corrupt.<timestamp>`，停止自動寫入回報 `DB_CORRUPTED`。 | `EC-46`: `refresh-token` 逾時 → 重試 2 次（5s / 15s），保留原檔回傳 Exit Code `1`。 | `EC-47`: 到期任務原圖遺失 → 轉 `FAILED_MEDIA_MISSING`，不觸發發布。 | `EC-48`: 雙 `launchd` 實例同時喚醒 → `BEGIN IMMEDIATE` 原子搶鎖，每筆任務僅 1 個實例執行；崩潰後租約過期（600s）自動回收。 | `EC-49`: DB 權限非 `0o600` 或無法寫入 → 嘗試 `chmod 0o600`；失敗回報 `DB_PERMISSION_ERROR`。 |
| **FR-09** 安全護欄 | `EC-50`: URL 為空或 Token 檔為空 → 拒絕回報 `INVALID_URL` / `TOKEN_INVALID`。 | `EC-51`: URL 長度 > 2048 字元 → 拒絕回報 `URL_TOO_LONG`。 | `EC-52`: `http://`、內嵌帳密或非白名單網域 → 拒絕回報 `INSECURE_SCHEME_FORBIDDEN` / `URL_CREDENTIAL_FORBIDDEN` / `DOMAIN_NOT_ALLOWED`。 | N/A：Guard 本身不發起網路請求。 | `EC-53`: `.runtime/ig_api_token.json` 遺失 → Health 紅燈 `TOKEN_MISSING`，禁官方軌。 | `EC-54`: 續期併發寫入 → `flock` + `tempfile` + `os.replace` 原子替換維持 `0o600`。 | `EC-55`: Token 權限過寬 → 自動收緊 `0o600`；失敗回報 `TOKEN_PERMISSION_ERROR`。 |
| **FR-10** Textual TUI | `EC-56`: `media_inbox/` 無任何批次 → 顯示空狀態指引與路徑，不當機。 | `EC-57`: 批次 > 500 或文案 2200 字元 → 虛擬捲動清單與可捲動預覽區。 | `EC-58`: 數值欄輸入非數字 → 即時紅燈，禁按 `P` 執行 `stage`。 | `EC-59`: Debounce 搜尋逾時 → 狀態列顯示 `degraded_sources` 黃燈，不凍結 UI。 | `EC-60`: 操作中批次資料夾遭刪除 → 橫幅提示 `SCAN_MEDIA_MISSING` 並重整清單。 | `EC-61`: 連續按鍵輸入 → `@work(exclusive=True)` 取消前次請求，僅套用最新結果。 | `EC-62`: 視窗 < 80×24 → 顯示最小尺寸提示，防止排版崩潰。 |

---

## 6. FR × NFR 衝突比對表

> 0 空格。每格標註「無衝突」或「已決（決策依據）」。

| FR \ NFR | `NFR-01` 掃描 ≤3s | `NFR-02` L1 ≤50ms | `NFR-03` 外部 5s / 300ms | `NFR-04` 0600/大小上限 | `NFR-05` 零洩漏/去GPS | `NFR-06` 原圖唯讀 | `NFR-07` 覆蓋率 80/90 | `NFR-08` 平台/≤150MB |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **FR-01** | 已決（EXIF 僅讀標頭，≤3s 可達） | 無衝突 | 無衝突 | 已決（`batch_meta` ≤64KB、原檔 ≤100MB） | 已決（強制剝離 GPS 鍵） | 已決（嚴格唯讀開檔） | 無衝突 | 已決（`pillow-heif` 僅解碼單張標頭） |
| **FR-02** | 無衝突 | 無衝突 | 無衝突 | 無衝突 | 無衝突 | 無衝突 | 無衝突 | 無衝突 |
| **FR-03** | 無衝突 | 無衝突 | 無衝突 | 無衝突 | 無衝突 | 無衝突 | 無衝突 | 無衝突 |
| **FR-04** | 無衝突 | 無衝突 | 已決（線上驗帳號限 5s、失敗降級） | 無衝突 | 無衝突 | 無衝突 | 無衝突 | 無衝突 |
| **FR-05** | 無衝突 | 已決（L1 僅記憶體/YAML） | 已決（外部 5s 不重試保流暢） | 已決（記憶庫 0600） | 已決（遇驗證不繞過、Token 不入 log） | 無衝突 | 無衝突 | 已決（選配 L2 避免強制依賴） |
| **FR-06** | 已決（轉檔於發布/預覽執行，不在掃描時） | 無衝突 | 無衝突 | 已決（輸出 ≤8MB、原檔 ≤100MB） | 已決（輸出重建無 GPS 之 JPEG） | 已決（寫入 `.runtime/prepared/`） | 無衝突 | 已決（逐張轉檔釋放記憶體） |
| **FR-07** | 無衝突 | 無衝突 | 已決（Graph API 獨立於 TUI Debounce，單次 15s） | 已決（Token 與 DB 均 0600） | 已決（遮蔽 Token） | 已決（不修改原圖） | 無衝突 | 已決（`playwright` 按需連線外部 Chrome） |
| **FR-08** | 無衝突 | 無衝突 | 無衝突 | 已決（`darui.db` 0600） | 已決（遮蔽 Token） | 已決（只讀雜湊指紋） | 無衝突 | 已決（macOS `launchd`） |
| **FR-09** | 無衝突 | 無衝突 | 無衝突 | 已決（Token 0600） | 已決（遮蔽 Token + 精確白名單） | 無衝突 | 無衝突 | 無衝突 |
| **FR-10** | 無衝突 | 無衝突 | 已決（300ms Debounce + `exclusive=True`） | 已決（記憶庫與草稿 0600） | 已決（不顯示明文 Token） | 已決（無改/刪原圖按鈕） | 已決（UI 層納全域 80% 覆蓋率） | 已決（Textual 常駐 ≤150MB） |

---

## 7. 需求追溯矩陣（FR → AC/EC → TASK → 測試 ID）

> 測試 ID 格式：`T-R1-AC-xx` 對應 `[正常]` 類 AC；`T-R2-AC-xx` 對應 `[異常]` 類 AC；`T-R2-EC-xx` 對應 `EC-xx`。

| FR | AC / EC | 實作任務 | 預定測試 ID |
| :--- | :--- | :--- | :--- |
| **FR-01** | `AC-01`, `AC-02`, `AC-03` | `TASK-03` | `T-R1-AC-01`, `T-R1-AC-02`, `T-R1-AC-03` |
| **FR-01** | `AC-04`, `AC-05`, `EC-01`–`EC-06` | `TASK-03` | `T-R2-AC-04`, `T-R2-AC-05`, `T-R2-EC-01`–`T-R2-EC-06` |
| **FR-02** | `AC-06`, `AC-09` | `TASK-02` | `T-R1-AC-06`, `T-R1-AC-09` |
| **FR-02** | `AC-07`, `AC-08`, `AC-10`, `AC-39`, `EC-07`–`EC-10` | `TASK-02` | `T-R2-AC-07`, `T-R2-AC-08`, `T-R2-AC-10`, `T-R2-AC-39`, `T-R2-EC-07`–`T-R2-EC-10` |
| **FR-03** | `AC-11` | `TASK-04` | `T-R1-AC-11` |
| **FR-03** | `AC-12`, `AC-13`, `EC-11`–`EC-15` | `TASK-04` | `T-R2-AC-12`, `T-R2-AC-13`, `T-R2-EC-11`–`T-R2-EC-15` |
| **FR-04** | `AC-14` | `TASK-05` | `T-R1-AC-14` |
| **FR-04** | `AC-15`, `AC-16`, `EC-16`–`EC-21` | `TASK-05` | `T-R2-AC-15`, `T-R2-AC-16`, `T-R2-EC-16`–`T-R2-EC-21` |
| **FR-05** | `AC-17`, `AC-18`, `AC-19` | `TASK-08` | `T-R1-AC-17`, `T-R1-AC-18`, `T-R1-AC-19` |
| **FR-05** | `AC-20`, `AC-21`, `EC-22`–`EC-28` | `TASK-08` | `T-R2-AC-20`, `T-R2-AC-21`, `T-R2-EC-22`–`T-R2-EC-28` |
| **FR-06** | `AC-22`, `AC-23` | `TASK-06` | `T-R1-AC-22`, `T-R1-AC-23` |
| **FR-06** | `AC-24`, `EC-29`–`EC-35` | `TASK-06` | `T-R2-AC-24`, `T-R2-EC-29`–`T-R2-EC-35` |
| **FR-07** | `AC-25`, `AC-26` | `TASK-09`, `TASK-10` | `T-R1-AC-25`, `T-R1-AC-26` |
| **FR-07** | `AC-27`, `AC-28`, `EC-36`–`EC-42` | `TASK-09`, `TASK-10` | `T-R2-AC-27`, `T-R2-AC-28`, `T-R2-EC-36`–`T-R2-EC-42` |
| **FR-08** | `AC-29`, `AC-30`, `AC-31` | `TASK-07`, `TASK-11` | `T-R1-AC-29`, `T-R1-AC-30`, `T-R1-AC-31` |
| **FR-08** | `AC-32`, `AC-33`, `EC-43`–`EC-49` | `TASK-07`, `TASK-11` | `T-R2-AC-32`, `T-R2-AC-33`, `T-R2-EC-43`–`T-R2-EC-49` |
| **FR-09** | `AC-34` | `TASK-02`, `TASK-09` | `T-R1-AC-34` |
| **FR-09** | `AC-35`, `EC-50`–`EC-55` | `TASK-02`, `TASK-09` | `T-R2-AC-35`, `T-R2-EC-50`–`T-R2-EC-55` |
| **FR-10** | `AC-36`, `AC-37` | `TASK-12` | `T-R1-AC-36`, `T-R1-AC-37` |
| **FR-10** | `AC-38`, `EC-56`–`EC-62` | `TASK-12` | `T-R2-AC-38`, `T-R2-EC-56`–`T-R2-EC-62` |

---

## 8. 階段 2 人工審核基準表（取用基準）

| 維度 | 檢核項目 | 合格標準 | 對應依據 |
| :--- | :--- | :--- | :--- |
| **1. AC 符合度** | 全部 39 條 `AC-01`–`AC-39` | 100% 實作且單元測試對應通過；無遺漏與降標。 | 第 2 節 |
| **2. EC 邊界覆蓋** | 全部 62 條 `EC-01`–`EC-62` | 每個例外皆有明確拒絕/重試/降級行為；0 處空 `except:`。 | 第 5 節 |
| **3. NFR 與架構** | 權限、唯讀、脫敏、覆蓋率、記憶體、模組分層 | `0o600` 權限檢查通過、`media_inbox/` 零異動、核心 10 模組覆蓋率 `>= 90%`、無本地 LLM 殘留依賴。 | 第 1、3、4 節 |
| **4. 計畫達成度** | `docs/01_plan.md` 中 `TASK-01`–`TASK-12` | 所有任務完成並通過各自驗證指令；無未授權檔案變更。 | `docs/01_plan.md` |

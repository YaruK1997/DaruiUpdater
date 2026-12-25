# `local-agent-up` 核心功能地圖與混合架構轉型藍圖

> **產出日期**：2026-12-25  
> **來源專案**：`/Users/yaru/Desktop/side-project/local-agent-up`  
> **轉型方向**：放棄 `llama.cpp` / Gemma 4 E4B 本地模型相關元件，轉型為 **「純 Python 核心 ＋ 官方 Instagram Graph API ＋ 類爬蟲 CDP 補位軌 ＋ 嚴格參數驗證 ＋ Textual TUI」**。

---

## 1. 系統轉型總覽（ASCII 架構對照）

```text
[Before：本地 4B 模型驅動架構]
  使用者 ──► agy-local ──► gemini_bridge (:8090) ──► llama.cpp (Gemma 4 E4B, :8080)
                              │  (受限 10 工具預算 / 320 字描述 / Thinking 延遲)
                              ▼
                     mcp_social_server.py (10 工具)
                              │
                              ▼
                  Chrome CDP (:9222) ──► Instagram Web (全靠 DOM 操作)
                  FastAPI Web UI (:8095)

─────────────────────────────────────────────────────────────────────────────

[After：無本地模型・官方 API ＋ 類爬蟲混合架構]
  使用者 ──► Textual TUI / CLI (全鍵盤操作・即時校驗紅綠燈)
                  │
                  ▼
     [Strict Validator Layer]  ◄── Pydantic v2 (strict=True, extra="forbid")
       (帳號/日期/文案/媒體/排程・Fail-Fast 攔截)
                  │
                  ▼
     [Hybrid Execution Router]
       ├─► 主軌：Official IG Graph API Adapter (發佈/輪播/協作者/照片標記/精確查詢)
       │         └─ 前提：Professional Account + 0600 長效 Token + 暫存公開圖床
       │
       └─► 補位軌：CDP Crawler Adapter (Chrome :9222 持久化登入態)
                 └─ 任務：模糊搜尋 Coser / 個人帳號驗證 / 免圖床直傳 / ig_native 排程
                  │
                  ▼
     [Shared Safety & State Layer]
       ├─ PublishApprovalStore (兩階段單次 confirm_token, TTL 900s)
       ├─ PublishHistoryStore  (SHA-256 集合指紋・flock + 0600・原圖零異動)
       └─ ScheduleStore        (local_queue / ig_native 雙模式狀態機)
```

### 核心設計原則
- **零本地推論負擔**：移除 `llama-server`、Metal 佔用、Bridge 轉譯與 4B 工具數上限妥協。
- **嚴格 Fail-Fast 參數閘門**：所有欄位在觸碰官方 API 或 Chrome 前就完成型別、正則、實曆日與邊界檢查。
- **兩階段人工核可不退讓**：任何發佈／排程動作必經「預覽＋單次 `confirm_token`」才可執行。
- **原始素材唯讀保護**：絕不搬移、修改或刪除 `media_inbox/` 內的原始照片。
- **專案邊界收斂**：Token、草稿、快取與歷史帳本維持 `0600` 權限與 `flock` 原子寫入。

---

## 2. 核心功能地圖（Retained Core Capabilities）

```text
IG Automation Core
 ├── 1. 媒體收件匣掃描與 EXIF 分析
 │    ├── 兩層目錄掃描 (subdir / grandchild 多批次佇列)
 │    ├── 關鍵字萃取 (剔除日期 / FF / CWT / PF / DayN)
 │    ├── GPS 脫敏 EXIF 讀取 (DateTimeOriginal / 長寬比 / 方向)
 │    └── 輪播檢核 (1..10 張上限 + 直橫混用告警)
 │
 ├── 2. IG 搜尋與帳號辨識
 │    ├── 本機記憶庫比對 (known_handles.yaml)
 │    ├── IG Web 多語系搜尋抽屜 (EN / ZH-TW / JA)
 │    └── 候選評分排序 + 強制人工確認 (needs_confirm=true)
 │
 ├── 3. 文案範本引擎與離線草稿
 │    ├── YAML 範本渲染 (ig_cosplay_event_v1)
 │    ├── Hashtag 去重正規化 (<=30) & @mention 分段驗證 (<=20)
 │    ├── 4 層覆蓋優先序 (Explicit > Draft > batch_meta > Auto)
 │    └── 缺欄 <TODO_*> 標記 + required_prompts + 0600 原子落盤
 │
 ├── 4. 發佈前防錯校驗
 │    ├── 場次日曆交叉核對 (event_code + DayN vs 實際日期)
 │    ├── EXIF 拍攝日誤差比對 (exif_max_day_diff)
 │    └── 帳號存在性與 404 / 不可標記偵測
 │
 ├── 5. 協作者邀請與照片人物標記
 │    ├── 協作者設定 (預設 yaru_tsukumo，可顯式關閉)
 │    └── 照片人物標記 (上限 20・first / all 範圍)
 │
 └── 6. 雙軌排程發文與防重發帳本
      ├── 排程狀態機 (PENDING_APPROVAL -> SCHEDULED -> PUBLISHED)
      ├── 多批次錯開計算 (compute_staggered_schedule)
      ├── 單次核可 Token (TTL 900s)
      └── SHA-256 順序無關集合指紋帳本 (原圖零異動)
```

| 功能模組 | 保留來源檔案 | 核心函式 / 類別 | 關鍵規格與行為 |
| :--- | :--- | :--- | :--- |
| **收件匣掃描** | `src/social/inbox_discovery.py` | `discover_inbox_batches()`<br>`extract_coser_query()`<br>`match_known_handles()` | 支援 `max_depth=2`（`subdir` / `grandchild`）；自動排除隱藏檔與 `batch_meta.yaml`；偵測 `carousel_aspect_warning` 與 `exceeds_carousel_limit`（`>10`）。 |
| **EXIF 脫敏讀取** | `src/social/exif_reader.py` | `inspect_image_exif()` | 讀取拍攝日、寬高、長寬比與方向（`portrait` / `landscape`），強制剝離 GPS 座標資訊。 |
| **文案建構與正規化** | `src/social/caption_builder.py` | `build_caption()`<br>`validate_and_normalize_mention()`<br>`segment_caption_for_mentions()` | Hashtag 不分大小寫去重（上限 `30`）、`@mention` 驗證與分段（上限 `20`）、總長度上限 `2200` 字元、支援 `block` / `inline`。 |
| **YAML 範本引擎** | `src/social/template_engine.py`<br>`templates/ig_cosplay_event_caption.yaml` | `load_template()`<br>`render_template()`<br>`validate_template_date()` | 以 `ig_cosplay_event_v1` 為預設範本；強制實曆日驗證、自動產生 `{event_code_lower}`、禁止殘留 `{` / `}`。 |
| **離線草稿引擎** | `src/social/draft_builder.py` | `load_batch_meta()`<br>`build_batch_draft()`<br>`save_draft_bundle()`<br>`compute_staggered_schedule()` | 4 層優先序：`explicit` > `saved_draft` > 雙層 `batch_meta.yaml` > EXIF / 場次日曆 / 預設；缺欄輸出 `<TODO_*>` 與 `required_prompts`；以 `0600` 寫入 `.runtime/drafts/`。 |
| **發佈前防錯校驗** | `src/social/verifier.py`<br>`config/events_calendar.yaml` | `run_pre_stage_verification()`<br>`verify_event_calendar_and_hashtags()`<br>`verify_handles()` | 比對 `event_code` + `DayN` 與場次日曆、攔截漏填 `#event_code` 與跨場次衝突標籤、比對 EXIF 拍攝日誤差（預設 `±1` 天）、檢查 `@handle` 404 與登入態。 |
| **IG 搜尋與互動** | `src/platforms/instagram.py` | `search_accounts()`<br>`_score_search_candidate()`<br>`_configure_collaborator()`<br>`_apply_photo_tags()` | 支援 EN / ZH-TW / JA 語系 selector；搜尋候選依精確/前綴/子字串評分；協作者預設 `yaru_tsukumo`；照片標記支援 `first` / `all` 並偵測「無法被標註」帳號。 |
| **排程模型與 Worker** | `src/scheduler/models.py`<br>`src/scheduler/store.py`<br>`src/scheduler/worker.py` | `ScheduleJob`<br>`JobStatus`<br>`parse_schedule_time()`<br>`ScheduleStore` | 支援 `local_queue` 與 `ig_native`（`+20m ~ +75d`）；狀態含 `PENDING_APPROVAL`、`SCHEDULED`、`RUNNING`、`PUBLISHED`、`FAILED`、`FAILED_MEDIA_MISSING`、`PAUSED_AUTH_REQUIRED`、`CANCELLED`。 |
| **防重發歷史帳本** | `src/social/publish_history.py` | `compute_batch_fingerprint()`<br>`PublishHistoryStore` | 順序無關 SHA-256 集合指紋，透過 `fcntl.flock` ＋ `0600` 寫入 `.runtime/publish_history.json`，腐損自動備份重建；預設跳過 `already_posted` 批次（支援 `force_redraft`）。 |
| **基礎安全護欄** | `src/browser/guards.py` | `DomainGuard`<br>`MediaGuard`<br>`PublishApprovalStore`<br>`human_jitter()` | 域名白名單、禁止 URL 內嵌帳密、防止 `..` 與 symlink 逃逸出 `media_inbox/`、單檔 `<=100MB`、單次 `confirm_token` TTL `900s`。 |

---

## 3. 退場清單：放棄 Local Model 相關元件

| 退場類別 | 目標檔案 / 區段 | 退場原因 |
| :--- | :--- | :--- |
| **推論啟動與守護腳本** | `scripts/start_llama.sh`<br>`scripts/start_bridge.sh`<br>`scripts/agy-local` | 不再啟動 `llama-server`、`:8090` Bridge 與綁定本地模型的 `agy` 包裝腳本。 |
| **橋接與本地 Agent 核心** | `src/gemini_bridge.py`<br>`src/agent_core.py` | 移除 OpenAI/Gemini payload 轉譯、Thinking 熱切換、工具裁切與 `local-agent` system instructions。 |
| **本地模型設定區塊** | `config/settings.yaml`（`llama:`、`bridge:`） | 移除 `hf_repo`、`ctx_size`、`n_gpu_layers`、`max_system_chars`、`max_tools`、`priority_tool_prefixes`。 |
| **4B 妥協限制與視覺推論** | `src/mcp_social_server.py`（`10` 工具硬上限、`<=320` 字 docstring、`browser_screenshot` 的 `analyze_image_with_llama`） | 不再遷就 4B 模型的工具容量；轉由純 Python 模組直接調度。 |
| **4B Prompt 與相關路線圖** | `templates/prompts/*`<br>`docs/08_roadmap_and_plans.md`（`v0.7.5` Thinking 熱切換、`v0.8.0` Gemma 4 視覺選圖） | 改以確定性程式與人工 TUI 操作取代自然語言防幻覺規範。 |
| **選配依賴與 Web UI 替代** | `pyproject.toml` 中的 `google-antigravity`<br>`src/ui/app.py`（`FastAPI :8095`，視 TUI 落地時程漸進替換） | 若完全轉為獨立 Python TUI 工具，可一併移除 `google-antigravity`；Web UI 可先凍結或保留為遷移過渡期對照。 |

---

## 4. 新目標架構：官方 API ＋ 類爬蟲混合模式

```text
                       ┌─────────────────────────────┐
                       │   Hybrid Execution Router   │
                       └──────────────┬──────────────┘
                    ┌─────────────────┴─────────────────┐
                    ▼                                   ▼
   ┌─────────────────────────────────┐  ┌─────────────────────────────────┐
   │   Official IG Graph API Adapter │  │     CDP Crawler Adapter (:9222) │
   │         (主發佈／查詢軌)         │  │          (補位／搜尋軌)          │
   ├─────────────────────────────────┤  ├─────────────────────────────────┤
   │ • 單圖 / 輪播建立與發佈 (1–10張) │  │ • 全站關鍵字模糊搜尋 Coser       │
   │ • 協作者邀請 (collaborators)     │  │ • 個人帳號 Profile 存在性/Bio 驗證│
   │ • 照片標記 (user_tags: x, y)     │  │ • 免圖床本地直傳 fallback        │
   │ • 地點 / Alt Text / 自身貼文讀取 │  │ • IG Web 原生排程 (ig_native)    │
   │ • Business Discovery 精確查詢    │  │ • Caption @mention Typeahead 綁定│
   └─────────────────────────────────┘  └─────────────────────────────────┘
```

### 能力分工矩陣

| 任務 | 首選軌道 | 降級 / 補位軌道 | 關鍵前提與注意事項 |
| :--- | :--- | :--- | :--- |
| **單圖 / 輪播發佈（1–10 張）** | 官方 Graph API | CDP 類爬蟲 | API 須使用暫存公開 URL（如 Cloudflare R2 / S3 presigned URL），發佈完成後立即刪除暫存檔。 |
| **協作者邀請（Collab）** | 官方 Graph API（`collaborators`） | CDP 類爬蟲（`_configure_collaborator`） | 預設 `yaru_tsukumo`；受官方支援帳號類型與邀請上限規範。 |
| **照片人物標記** | 官方 Graph API（`user_tags`） | CDP 類爬蟲（`_apply_photo_tags`） | 官方 API 支援精確座標 `x, y ∈ [0.0, 1.0]`（預設中央 `0.5, 0.5`）。 |
| **全站關鍵字搜尋 Coser** | **CDP 類爬蟲**（XHR 攔截優先） | DOM Search Drawer 解析 | 官方 Graph API 不提供一般關鍵字搜帳號功能。 |
| **已知精確 `@handle` 驗證** | 官方 Business Discovery（商業/創作者） | CDP 類爬蟲（Profile 頁偵測 404） | 個人帳號查無 Business Discovery 資料時，改走 CDP 唯讀確認。 |
| **排程發佈** | `local_queue`（本機 Worker 叫官方 API） | `ig_native`（CDP 操作 Web 排程） | 預設採 `local_queue` 免常駐開 Chrome；`ig_native` 須符合 `+20m ~ +75d`。 |
| **Caption `@mention` 綁定** | 官方 API 純文字 `@handle` | CDP Typeahead 精確比對選單 | 需區分 `mention_mode="typeahead"` 與 `"plain"` 行為。 |

### 官方 API 必要前提
1. IG 帳號須切換為 **Professional Account（Business 或 Creator）**，並綁定對應 Facebook Page / Meta App。
2. 長效 Access Token 儲存於本機 `.runtime/ig_api_token.json`（權限 `0600`、列 `.gitignore`），內建到期前自動檢查與續期提醒。
3. 媒體上傳採「短期公開物件暫存（presigned URL）」策略，發佈成功或失敗即觸發清理，避免長期暴露原圖。

### 資安與風控紅線
- 保留 `DomainGuard`（限縮允許域名，禁 URL 內嵌帳密）與 `MediaGuard`（限縮 `media_inbox/`，禁 `..` 與 symlink 逃逸）。
- **絕不繞過登入、2FA 或 CAPTCHA**：CDP 軌遇驗證一律截圖、寫入 `PAUSED_AUTH_REQUIRED`，交由使用者在可見 Chrome 完成。
- 類爬蟲軌保留 `human_jitter(0.6, 1.5)` 與搜尋 TTL 快取，避免高頻觸發限流。
- 發佈與排程一律需經 `PublishApprovalStore` 單次 `confirm_token`（TTL `900s`）。

---

## 5. 嚴格參數格式驗證規格（Strict Validation Contract）

新架構建議統一建立 `src/validation/schemas.py`，所有輸入模型皆啟用 **Pydantic v2 `ConfigDict(strict=True, extra="forbid")`**，禁止隱式型別轉型（例如拒收 `bool` 偽裝成 `int`）與未知欄位。

| 參數領域 | 欄位 | 型別 / 允許值 | 正則 / 邊界 / 跨欄規則 |
| :--- | :--- | :--- | :--- |
| **帳號與 Handle** | `coser_handle` | `str`（必填於發佈） | `^[A-Za-z0-9._]{1,30}$`，禁 `..`、禁結尾 `.`、禁多重 `@`。內部模型統一**不含 `@`**；YAML/API 入口嚴格拒收前導 `@`，僅專屬 CLI/TUI 互動入口可去 `@` 並對雙值衝突拋錯。 |
| **帳號與 Handle** | `collaborator` | `str \| None` | 同 Handle 規則；預設 `"yaru_tsukumo"`；顯式 `""` 或 `null` 可關閉。 |
| **帳號與 Handle** | `photo_tag_handles` | `list[str]` | 同 Handle 規則，不分大小寫去重後上限 **`20`** 個。 |
| **帳號與 Handle** | `photo_tag_scope` | `Literal["first", "all"]` | 預設 `"first"`。 |
| **日期與場次** | `year` | `int` | `1900 <= year <= 2100`；嚴格拒收 `bool` 與數字字串。 |
| **日期與場次** | `month_abbr` | `str` | 英文標準縮寫白名單（`Jan.`..`Dec.` / `June` / `July` / `Sept`）。 |
| **日期與場次** | `day` | `int` | `1 <= day <= 31`，且 `(year, month, day)` 須通過 `datetime.date()` 實曆日檢查。 |
| **日期與場次** | `event_code` | `str` | `^[A-Za-z]{1,8}[0-9]{1,4}$`（例：`FF47`、`CWT74`、`PF41`）。 |
| **日期與場次** | `day_num` | `int` | `day_num >= 1`；拒收 `bool`。 |
| **文案與標籤** | `caption` | `str` | 總字數 `<= 2200`；渲染後**嚴禁殘留 `{` 或 `}`**。 |
| **文案與標籤** | `hashtags` / `extra_hashtags` | `list[str]` | 合併並去重後總數 `<= 30`；必須包含對應 `#{event_code_lower}` 且**禁止出現其他場次衝突標籤**。 |
| **文案與標籤** | `mentions` | `list[str]` | 總數 `<= 20`；格式同 Handle 規則（不含 email）。 |
| **文案與標籤** | `hashtag_placement` | `Literal["block", "inline"]` | 預設 `"block"`（以 `\n\n` 分隔）。 |
| **文案與標籤** | `mention_mode` | `Literal["typeahead", "plain"]` | 預設 `"typeahead"`。 |
| **媒體與檔案** | `media_paths` | `list[Path]` | 數量 **`1..10`**；限 `media_inbox/` 內實體檔案；禁 `..` 與逃逸 symlink；副檔名限 `.jpg/.jpeg/.png/.webp/.heic/.mp4/.mov`；單檔 `0 < size <= 100MB`。 |
| **媒體與檔案** | `aspect_ratio` | `Literal["original", "1:1", "4:5", "16:9"]` | 預設 `"original"`。 |
| **媒體與檔案** | `user_tags`（官方 API 座標） | `list[UserTag]` | `{username: str, x: float, y: float}`，嚴格限制 `0.0 <= x <= 1.0` 且 `0.0 <= y <= 1.0`。 |
| **設定檔白名單** | `batch_meta.yaml` | YAML Mapping | 單檔 `<= 64KB`；`yaml.safe_load`；**僅允許 16 個白名單鍵**（`template_id`, `coser_handle`, `year`, `month_abbr`, `day`, `event_code`, `day_num`, `extra_hashtags`, `collaborator`, `photo_tag_handle`, `photo_tag_scope`, `aspect_ratio`, `schedule_mode`, `schedule_at`, `schedule_start`, `schedule_interval_hours`），未知鍵即刻拒載。 |
| **排程時間** | `schedule_mode` | `Literal["local_queue", "ig_native"]` | 預設改建議 `"local_queue"`（搭配官方 API）；選用 `"ig_native"` 時走 CDP。 |
| **排程時間** | `schedule_at` | `str \| None` | 嚴格 ISO-8601（無時區套用 `Asia/Taipei`）；必大於當前時間；`ig_native` 須介於 **`+20 分鐘` 至 `+75 天`**。 |
| **排程時間** | `schedule_start` + `schedule_interval_hours` | `str \| None` + `float \| None` | **必須成對提供**；間隔須為有限正數（`math.isfinite(x) and x > 0`）；不可與顯式 `schedule_at` 同時衝突。 |

### 統一錯誤回應結構（Fail-Fast）

所有驗證失敗在進入 API 或 Chrome 前攔截，統一回傳結構化錯誤物件，絕不靜默補值或發出殘缺貼文：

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

---

## 6. 後續規劃 A：TUI 介面設計（`Textual` + `Rich`）

### 選型理由
- **低維運成本**：免啟動 FastAPI `:8095`、免維護 `ui.token` / CSRF Header / 瀏覽器頁籤。
- **全鍵盤高效率**：批次審閱、搜尋選取、修正參數、觸發校驗與排程一氣呵成。
- **原生結構化顯示**：即時渲染 Pydantic 嚴格校驗紅綠燈、EXIF 與場次比對結果及文案預覽。

### 主畫面 Wireframe（ASCII）

```text
+--------------------------------------------------------------------------------+
| IG Publisher TUI [API: OK (52d left)] [CDP: READY] [TZ: Asia/Taipei]           |
+------------------------+-------------------------------------------------------+
| media_inbox (3)        | Batch: 乙醚/1  (3 photos | SONY ILCE-7M4 | 2:3 OK)    |
|                        | EXIF: 2026-12-12  | Calendar: CWT74 Day1 [MATCHED]    |
| > [!] 乙醚/1  (缺帳)   +-------------------------------------------------------+
|   [!] 乙醚/2  (缺帳)   | coser_handle    : [ <TODO>              ] [ERR: 必填] |
|   [x] 乙醚/3  (已發)   | event/day       : [ CWT74 ] Day [ 1 ]     [OK]        |
|                        | collaborator    : [ yaru_tsukumo ]        [OK]        |
|                        | photo_tag_scope : (•) first  ( ) all      [OK]        |
|                        | schedule_mode   : (•) local_queue  ( ) ig_native      |
|                        | schedule_at     : [ 2026-12-26T20:00+08 ] [OK]        |
|                        | extra_hashtags  : [ #角色名 #作品名      ] [5/30 OK]  |
|                        +-------------------------------------------------------+
|                        | Caption Preview (58 / 2200 chars)                     |
|                        | 2026 Dec. 12 CWT74 Day1                               |
|                        | In Frame: @<TODO_COSER_HANDLE>                        |
|                        | #cosplay #cwt74 #コスプレ                             |
+------------------------+-------------------------------------------------------+
| [S] IG搜尋  [E] 編輯  [V] 嚴格校驗  [P] Stage 產生 Token  [Q] 排程佇列  [?] 說明 |
+--------------------------------------------------------------------------------+
```

### 4 個核心 View
1. **Inbox & Drafts View（主畫面）**：批次清單、防重發狀態燈號（`already_posted`）、參數編輯、即時校驗紅綠燈與文案預覽。
2. **IG Search Modal（`[S]` 彈窗）**：輸入關鍵字即時跑三層級搜尋漏斗（L1 記憶庫 → L2 官方 API → L3 CDP 類爬蟲），顯示來源標籤、頭像連結與分數；確認後一鍵寫入草稿並選配「記住至 `known_handles.local.yaml`」。
3. **Schedule Queue & History View（`[Q]` 佇列頁）**：檢視 `local_queue` / `ig_native` 任務狀態、`PAUSED_AUTH_REQUIRED` 告警、取消/重試動作與 SHA-256 歷史帳本。
4. **Health & Auth View（健康檢查頁）**：顯示官方 Graph API Token 剩餘天數、暫存圖床連線狀態、CDP `:9222` 登入態及 IG UI Selector 巡檢結果。

### 分階段里程碑與工時預估
| 階段 | 交付內容 | 預估工時 |
| :--- | :--- | :--- |
| **Phase 1：骨架與嚴格驗證** | 移除 Local Model 依賴、建立 `src/validation/schemas.py`（Pydantic v2 `strict=True, extra="forbid"`）與單元測試 | 0.5–1 天 |
| **Phase 2：官方 API Adapter** | 實作 Graph API 發佈（輪播/協作者/座標標記）、暫存公開 URL 管理與 Token 檢查 | 1–2 天 |
| **Phase 3：搜尋漏斗升級** | 整合 L1 記憶庫 + L2 Business Discovery + L3 CDP XHR 攔截與 TTL 快取 | 1 天 |
| **Phase 4：Textual TUI** | 實作主畫面、搜尋彈窗、排程佇列、兩階段 `confirm_token` 確認框 | 1.5–2 天 |

---

## 7. 後續規劃 B：IG 搜尋功能升級架構

```text
  input: subdir_name / 手動關鍵字
           │
           ▼
  [extract_coser_query()] ──► 剔除日期 / FF / CWT / PF / DayN
           │
           ▼
  ┌───────────────────────────────────────────────────────────┐
  │ L1：本機離線記憶庫 (<10ms・0 請求)                         │
  │     config/known_handles.local.yaml (別名 / 角色 / 標籤組) │
  └─────────────────────────┬─────────────────────────────────┘
                            │ (未命中或使用者要求擴搜)
                            ▼
  ┌───────────────────────────────────────────────────────────┐
  │ L2：官方 Graph API — Business Discovery (低風險・精確查)   │
  │     僅在輸入疑似合法 handle 時觸發 (查商業/創作者帳號)     │
  └─────────────────────────┬─────────────────────────────────┘
                            │ (非精確 handle 或屬個人帳號)
                            ▼
  ┌───────────────────────────────────────────────────────────┐
  │ L3：類爬蟲模糊搜尋 (CDP Chrome :9222・先查 15m TTL 快取)   │
  │   ├─ 主策略：Playwright page.on("response") 攔截搜尋 XHR   │
  │   │          (直接解析 JSON: username / full_name / verify)│
  │   └─ 降級策略：現行 EN / ZH-TW / JA DOM Search Drawer      │
  └─────────────────────────┬─────────────────────────────────┘
                            │ (遇 login_required / 2FA 立即暫停)
                            ▼
  [TUI 候選排序清單] (一律標記 needs_confirm=true)
           │
           ▼ (使用者確認選取)
  寫入 batch_meta.yaml / 草稿  +  選配一鍵記憶至 known_handles.local.yaml (0600 + flock)
```

### 關鍵強化點
1. **XHR 攔截優先於 DOM 解析**：避免 IG 前端改版造成 `unknown_state`；只有在 XHR 格式異動時才退回 DOM 抽屜備援。
2. **本機 TTL 快取（15 分鐘）**：重複打開同批次或切換視圖不重複打 IG 搜尋端點，降低限流風險。
3. **三層來源明確標記**：候選列固定帶有 `source: "local_memory" | "official_api" | "cdp_xhr" | "cdp_dom"`，讓使用者一眼辨識可信度。
4. **人工確認閉環沉澱**：每次確認的 Coser Handle 與常用作品標籤可一鍵寫回 `known_handles.local.yaml`（`0600` + `flock`），越用越快達成 L1 離線命中。

---

## 8. 參考來源檔案清單

- `config/settings.yaml`
- `config/events_calendar.yaml`
- `templates/ig_cosplay_event_caption.yaml`
- `src/browser/guards.py`
- `src/platforms/instagram.py`
- `src/social/inbox_discovery.py`
- `src/social/exif_reader.py`
- `src/social/caption_builder.py`
- `src/social/template_engine.py`
- `src/social/draft_builder.py`
- `src/social/verifier.py`
- `src/social/publish_history.py`
- `src/scheduler/models.py`
- `src/scheduler/store.py`
- `src/scheduler/worker.py`
- `src/mcp_social_server.py`
- `src/ui/app.py`
- `docs/08_roadmap_and_plans.md`

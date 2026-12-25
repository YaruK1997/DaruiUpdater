# `local-agent-up` 重構規劃書：確定性排程發文與 TUI 參數輸入系統

## 1. 重構背景與目標

由於本地 LLM 模型在結構化欄位抽取、格式遵循與穩定性上表現不理想，本專案決定將原本依賴 Agent 推理的流程，重構為**確定性管線（Deterministic Pipeline）**。

### 核心目標
* **零幻覺與強制防呆**：以程式碼與 `Pydantic v2` 強制校驗取代模型猜測，未通過檢查的任務絕對不進入發文流程。
* **高效率輸入體驗**：開發基於 `Textual` 的終端機介面（TUI），支援資料夾命名自動解析、即時文案預覽與非同步搜尋建議。
* **穩定且低風控發布**：捨棄高維護成本與高風控的類爬蟲操作，直接串接 **Instagram Graph API（Content Publishing API）**。
* **模組解耦與可擴充**：將「參數輸入（TUI）」、「搜尋來源（Providers）」、「狀態儲存（Queue）」與「背景發布（Publisher）」完全分離。

---

## 2. 系統四層管線架構

```text
[ 1. 輸入與搜尋層 (TUI & Providers) ]
   ├── 資料夾名稱自動解析（活動_作品_角色_@帳號）
   ├── CompositeSearchProvider（本地歷史 + 外部 httpx 非同步搜尋）
   └── Textual 雙欄介面（即時校驗狀態 + Jinja2 文案預覽）
                  │
                  ▼
[ 2. 強制檢查與範本層 (Core) ]
   ├── Pydantic v2（必填欄位、@handle 格式、Hashtag 去重、圖檔存在與張數上限）
   └── Jinja2 範本引擎（多版型切換、條件區塊、2,200 字元上限檢查）
                  │
                  ▼
[ 3. 任務佇列層 (Storage) ]
   └── SQLite / JSONL 任務佇列（狀態機：PENDING → PUBLISHING → PUBLISHED / FAILED）
                  │
                  ▼
[ 4. 背景排程與發布層 (Publisher) ]
   ├── 系統排程觸發（cron / launchd / Task Scheduler）
   ├── Pillow 轉檔（統一轉為 sRGB JPEG，符合 IG 8MB 限制）
   ├── 暫存圖床上傳（Cloudflare R2 / Cloudinary 取得公開 HTTPS URL）
   └── Instagram Graph API（建立媒體容器 → 發布 → 清除暫存圖檔）
```

---

## 3. 建議專案目錄結構

```text
local-agent-up/
├── core/
│   ├── models.py          # Pydantic v2 PostPayload（TUI 與排程器共用單一真實來源）
│   ├── templates.py       # Jinja2 文案範本管理與渲染
│   ├── parser.py          # 資料夾命名規則解析器
│   └── storage.py         # SQLite 任務佇列與歷史紀錄存取（MVP 階段可先用 JSONL）
├── providers/
│   ├── base.py            # SearchItem 與 SearchProvider Protocol 定義
│   ├── local_history.py   # 本地歷史紀錄查詢（後續可接入 rapidfuzz）
│   ├── external_wiki.py   # 外部非同步查詢（httpx.AsyncClient）
│   └── composite.py       # CompositeSearchProvider（asyncio.gather 併發合併與容錯）
├── tui/
│   ├── app.py             # Textual 主程式（表單、Debounce 搜尋、即時預覽）
│   └── styles.tcss        # 介面排版樣式
├── publisher/
│   ├── media_prep.py      # Pillow 圖片檢查與轉檔（JPEG / sRGB）
│   ├── temp_storage.py    # 暫存圖床上傳與發布後刪除（如 Cloudflare R2）
│   ├── ig_client.py       # Instagram Graph API 容器建立與發布實作
│   └── token_refresh.py   # 60 天長期 Access Token 自動續期腳本
├── tests/                 # Pytest 單元測試（針對 Pydantic 規則、解析器與範本）
└── pyproject.toml         # 依賴管理（textual, pydantic, jinja2, httpx, pillow）
```

---

## 4. 核心模組設計規格

### 4.1 強制參數檢查（Pydantic v2）
所有任務在寫入佇列前與背景發布前，皆須通過同一份 `PostPayload` 驗證：
* **必填文字欄位**：`event_name`、`work_name`、`character` 去除前後空白後不得為空。
* **帳號格式**：`account_handle` 須符合 `^@[A-Za-z0-9_.]+$`。
* **Hashtags**：自動補齊 `#` 前綴、禁止重複、數量限制 `1 ~ 30` 個。
* **圖片資產檢查**：確認 `image_dir` 存在且為資料夾；包含至少 1 張 `.jpg / .jpeg / .png`；總數不超過 IG 輪播上限（20 張）。
* **文案長度檢查**：渲染後的最終文案長度不得超過 `2,200` 字元。
* **排程時間**：強制解析為標準 `datetime`（`YYYY-MM-DD HH:MM`）。

### 4.2 TUI 介面與非同步搜尋（Textual + httpx）
* **自動預填**：於圖片資料夾欄位貼上路徑時，自動依 `_` 切分資料夾名稱並填入空白欄位；提供快捷鍵（`Ctrl+P`）強制覆寫。
* **防抖與背景執行**：使用 Textual `@work(exclusive=True)` 搭配 `300ms` Debounce，連續輸入時自動取消前一次未完成的查詢。
* **多來源合併（Composite Pattern）**：
  * 透過 `asyncio.gather` 併發查詢本地歷史與外部 API。
  * **容錯降級（Fail-Soft）**：攔截網路逾時與 HTTP 例外（放行 `asyncio.CancelledError`），確保斷網時本地歷史建議仍可正常運作。
  * 選單顯示來源標籤（如 `[歷史]`、`[Wiki]`），按 `Enter` 回填乾淨數值。

### 4.3 Instagram Graph API 串接規範與限制處理
針對商業／創作者帳號（支援 Instagram Login，免綁定 Facebook 粉專、個人自用免 App Review），需處理以下四項官方限制：
1. **圖片僅接受公開 HTTPS URL**：於發布前先以 `Pillow` 轉為 sRGB JPEG，上傳至 Cloudflare R2 或 Cloudinary 取得公開網址；發布成功後立即刪除暫存檔。
2. **無原生排程端點**：由本機作業系統排程（`cron` / `launchd` / Task Scheduler）定時喚醒發布腳本，撈取 `scheduled_at <= now` 且狀態為 `PENDING` 的任務。
3. **兩階段發布流程**：
   * 單圖：`POST /{ig-user-id}/media` → 確認狀態 `FINISHED` → `POST /{ig-user-id}/media_publish`。
   * 輪播：為每張圖建立子容器（`is_carousel_item=true`）→ 建立父容器 → 發布。
4. **Access Token 續期**：長期權杖效期為 60 天，建立獨立排程每 30 天呼叫 `/refresh_access_token` 自動更新。

---

## 5. 分階段實作路線圖

### Phase 1：核心骨架與 TUI MVP（已完成設計）
* [x] 建立 `PostPayload` Pydantic v2 強制檢查模型與 Jinja2 範本。
* [x] 實作 Textual 雙欄 TUI（左欄表單＋右欄即時驗證與文案預覽）。
* [x] 實作資料夾名稱自動解析預填與 `JSONL` 佇列寫入。
* [x] 建立 `CompositeSearchProvider` 整合本地歷史與 `httpx` 外部非同步搜尋。

### Phase 2：儲存升級與搜尋強化
* [ ] 將 `post_queue.jsonl` 替換為 **SQLite**，實作完整任務狀態機與冪等性保護（防止重複發文）。
* [ ] 導入 `rapidfuzz` 強化本地歷史模糊比對，並視需求新增特定領域外部 Provider（如 Bangumi API）。
* [ ] 於 TUI 新增「佇列檢視／編輯／刪除」分頁，方便在發布前修改已排程任務。
* [ ] 補齊 `core/` 模組的 Pytest 單元測試。

### Phase 3：Instagram Graph API 背景發布管線
* [ ] 完成 Meta 開發者後台應用建立，取得 Instagram Login 60 天長期 Access Token。
* [ ] 實作 `Pillow` 圖片前處理與 Cloudflare R2（或 Cloudinary）暫存上傳／自動清理模組。
* [ ] 實作 IG 單圖與輪播發布客戶端（含容器狀態輪詢、錯誤重試與失敗通知）。
* [ ] 設定系統排程（發文輪詢排程 ＋ 每 30 天 Token 自動續期排程），先以測試帳號進行端到端 Dry-run 驗證。
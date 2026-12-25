# DaruiUpdater 階段 1 規格自測與冷讀紀錄（`01_spec_review.md`）

> **對應規格**：[01_spec.md](file:///Users/yaru/Desktop/side-project/DaruiUpdater/docs/01_spec.md)（`v0.4.0-draft`）  
> **對應計畫**：[01_plan.md](file:///Users/yaru/Desktop/side-project/DaruiUpdater/docs/01_plan.md)（`v0.4.0-draft`）  
> **最終判定**：**PASS（R1 通過、R2 通過、R3 阻塞 0 題 / 非阻塞 9 題，准予進入 Human Gate 1 人工審核）**

---

## 1. 多輪規格自測總覽

```text
v0.1.0-draft ─► R1(PASS) ─► R2(PASS) ─► R3-1 (17 阻塞 / 13 非阻塞) ──► 使用者裁決 B-01/B-07
     │
v0.2.0-draft ─► R1(PASS) ─► R2(PASS) ─► R3-2 (10 阻塞 / 13 非阻塞) ──► 契約補強
     │
v0.3.0-draft ─► R1(PASS) ─► R2(PASS) ─► R3-3 ( 5 阻塞 /  9 非阻塞) ──► [滿 3 次暫停 → 使用者裁決 B-01~B-05，計數歸零]
     │
v0.4.0-draft ─► R1(PASS) ─► R2(PASS) ─► R3-Final ( 0 阻塞 /  9 非阻塞) ──► PASS (交付 Human Gate 1)
```

| 輪次 | 版本 | 執行次數 | 發現問題數 | 修正 / 裁決摘要 | 通過與否 |
| :--- | :--- | :---: | :--- | :--- | :---: |
| **R1（完整性與歧義）** | `v0.1.0-draft` | 1 | 0 處模糊詞；10 FR / 38 AC（皆含 GWT）；8 NFR（皆量化） | 初稿正則腳本修正全形冒號解析後全數通過 | PASS |
| **R2（邊界與衝突）** | `v0.1.0-draft` | 1 | 62 EC（10×7 無空格）；10×8 衝突矩陣 0 空格；追溯 100% | `TASK-01` 為骨架任務僅屬 `NFR-04/08` | PASS |
| **R3（獨立冷讀）** | `v0.1.0-draft` | 1 | 阻塞 17 題 / 非阻塞 13 題 | 發現 Meta 雙 Host、輪播 `user_tags` 層級、`publish_history UNIQUE`、`ig_native` 狀態機、影片格式矛盾與 4 份設定檔 schema 缺漏；交使用者拍板 `B-01`（IG Login + L2 選配）與 `B-07`（MVP 限縮靜態圖片 + `pillow-heif`） | FAIL |
| **R1（重跑）** | `v0.2.0-draft` | 2 | 0 處模糊詞；10 FR / 39 AC；8 NFR | 拆出 `AC-39` 獨立異常驗收 | PASS |
| **R2（重跑）** | `v0.2.0-draft` | 2 | 62 EC；10×8 矩陣 0 空格；追溯 100% | 同步更新 `01_plan.md` | PASS |
| **R3（獨立冷讀）** | `v0.2.0-draft` | 2 | 阻塞 10 題 / 非阻塞 13 題 | 補齊 `schedule_start` 展開、`schedule_mode × execution_mode` 矩陣、`dry_run` 終態、`settings.yaml` schema、`ScanReport`、正規化 5 項白名單、Graph API Header/JSON 編碼、CDP 發布步驟、缺 EXIF 規則 | FAIL |
| **R1（重跑）** | `v0.3.0-draft` | 3 | 0 處模糊詞；10 FR / 39 AC；8 NFR | 全數通過 | PASS |
| **R2（重跑）** | `v0.3.0-draft` | 3 | 62 EC；10×8 矩陣 0 空格；追溯 100% | 全數通過 | PASS |
| **R3（獨立冷讀）** | `v0.3.0-draft` | 3 | 阻塞 5 題 / 非阻塞 9 題 | 累計 3 次未過，依規範暫停交使用者裁決剩餘 5 題（`B-01`–`B-05`），裁決後計數歸零 | FAIL（觸發裁決） |
| **R1（歸零重跑）** | `v0.4.0-draft` | 1 | 0 處模糊詞；10 FR / 39 AC；8 NFR | 全數通過 | PASS |
| **R2（歸零重跑）** | `v0.4.0-draft` | 1 | 62 EC；10×8 矩陣 0 空格；追溯 100% | 全數通過 | PASS |
| **R3（獨立冷讀）** | `v0.4.0-draft` | 1 | **阻塞 0 題 / 非阻塞 9 題** | 契約、狀態機、外部 API、DOM Selector 外置與 AC 可斷言性全數確認無阻塞 | **PASS** |

---

## 2. 使用者關鍵裁決紀錄

| 編號 | 來源 | 議題 | 使用者最終裁決 |
| :--- | :--- | :--- | :--- |
| **D-01** | R3-1 `B-01` | Meta API 認證體系 | 採 **Instagram Login（`graph.instagram.com/v22.0`）** 為主，免綁 FB 粉專；L2 Business Discovery 設為選配（未配置時跳過直進 L3 CDP）。 |
| **D-02** | R3-1 `B-07` | MVP 媒體格式 | MVP 限縮**靜態圖片**（`.jpg/.jpeg/.png/.webp/.heic`，經 `pillow-heif` 轉 sRGB JPEG）；`.mp4/.mov` 列入 Out-of-Scope。 |
| **D-03** | R3-3 `B-01`–`B-03` | 時間窗口、`warnings` 容器、`ig_native` 回收 | 時間窗口校驗移至入口與 `stage_job(..., now=...)`；`SearchResponse` 新增 `warnings`、`prepare_media()` 回傳 `PrepareMediaResult(items, warnings)`；`ig_native` 寫入 `lease_until_utc`，由 `worker run-due` 獨立 SQL 標記逾期任務為 `FAILED`（不重搶）。 |
| **D-04** | R3-3 `B-04` | 錯誤傳遞契約 | 驗證與入口函式統一拋出 `DaruiError` / `DaruiValidationError(envelope)`；`discover_inbox_batches` 單批錯誤不中斷（寫 `batch.errors` + `is_blocked=True`）；`PublishResult` 補選填 `error_code`/`error_message`。 |
| **D-05** | R3-3 `B-05` | Chrome CDP DOM Selector 管理 | 外置為 `config/ig_selectors.yaml`（階段 2 自 `local-agent-up/src/platforms/instagram.py` 移植 EN/ZH-TW/JA selector）；Health View 依 `health_probe_keys` 探測。 |

---

## 3. 最終冷讀（R3-Final）非阻塞紀錄（留供階段 2 實作參考）

| 編號 | 位置 | 內容 | 階段 2 處置建議 |
| :--- | :--- | :--- | :--- |
| `NB-01` | §4.6 #3 `templates/ig_cosplay_event_v1.yaml` | `body_inline` 使用 `{% if work_name %}`，僅填 `character_name` 時漏印角色名 | `TASK-04` 建立 YAML 範本時改為與 `body_block` 一致之 `{% if work_name or character_name %}`。 |
| `NB-02` | §4.6 #6 `config/ig_selectors.yaml` | `schedule_datetime` 合併 `date`/`time` 欄位；另缺 `caption_input`、`mention_dropdown_item`、`tag_option`、`collaborator_option` | `TASK-01`/`TASK-10` 移植 `instagram.py` 時拆為 `schedule_date_input` / `schedule_time_input` 並補齊 4 鍵。 |
| `NB-03` | FR-01 第 113/116 行 | 有編輯殘留重複句；`query_tokens` 須先剔除日期再依 `-` 切詞 | `TASK-03` 實作固定「先移除日期正則、再切詞」。 |
| `NB-04` | FR-02 AC 敘述 vs §4.3 | AC 文字簡寫 `envelope` 的 `field`/`code` | `TASK-02` 單元測試斷言 `envelope.errors[0].field` 與 `.code`。 |
| `NB-05` | FR-07 簽名 | `confirm_job` 未顯式列 `db_path`；`compute_staggered_schedule` 未顯式列 `schedule_mode` | `TASK-07`/`TASK-11` 補 keyword-only DI 參數。 |
| `NB-06` | FR-08 人工重試 | `local_queue` 過期重試時更新 `payload_json.schedule_at` 並重算 `payload_sha256` | `TASK-11` 按此實作並相容原 `schedule_at=None`。 |
| `NB-07` | §4.5 `publish_history` DDL | 建議加 `UNIQUE(fingerprint_sha256, repost_seq)` 並於 `BEGIN IMMEDIATE` 內遞增 | `TASK-07` 建立 DDL 時加入複合唯一索引。 |
| `NB-08` | FR-05 複合搜尋 | `query` 拼 URL 前做 percent-encoding；`work_character_history` 沿用 `l1_min_score=0.70` | `TASK-08` 實作採 `urllib.parse.quote` 與 `httpx` params。 |
| `NB-09` | FR-06 / FR-07 | Meta 標準回應鍵與 `delete()` 缺檔冪等性（`unlink(missing_ok=True)`） | `TASK-06`/`TASK-09` 依標準慣例實作。 |

---

## 4. 冷讀審查子代理追蹤 ID
- R3-1：`71c60466-0b9f-445f-a00b-7eb75385e78c`（17 阻塞 / 13 非阻塞）
- R3-2：`ec4f1ba3-a6c9-4881-9172-9cf185222b79`（10 阻塞 / 13 非阻塞）
- R3-3：`51e683f1-5692-4c61-9481-d316fa82f43b`（5 阻塞 / 9 非阻塞）
- R3-Final：`6a5f7353-b426-401a-b1ba-689595888088`（**0 阻塞 / 9 非阻塞**）

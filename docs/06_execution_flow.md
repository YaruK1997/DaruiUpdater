# DaruiUpdater 實際執行流程圖（Stage 5）

> **版本**：`v0.4.0`
> **對應規格**：[01_spec.md](file:///Users/yaru/Desktop/side-project/DaruiUpdater/docs/01_spec.md)
> **對應測試報告**：[04_test_report.md](file:///Users/yaru/Desktop/side-project/DaruiUpdater/docs/04_test_report.md)
> **對應資安稽核**：[05_security_audit.md](file:///Users/yaru/Desktop/side-project/DaruiUpdater/docs/05_security_audit.md)

## 1. 端對端 ASCII 執行流程圖

```text
+------------------------------------------------------------------------------+
|  使用者入口: CLI (darui) / Textual TUI 4 視圖 / macOS launchd (300s / 30d)   |
|  - darui scan / verify / worker run-due / auth refresh-token / tui /         |
|    launchd install / health-serve (/healthz 200 OK)                          |
+------------------------------------+-----------------------------------------+
                                     |
                                     v
+------------------------------------------------------------------------------+
|  1. 收件匣掃描與 EXIF 脫敏 (inbox_scanner.py + exif_reader.py)               |
|     - 唯讀 2 層掃描 media_inbox/ (<= 20 張，靜態圖格式，排除 GPSInfo/座標)    |
|     - 4 層欄位合併 (explicit > saved_draft[sha256_12] > batch_meta > auto)   |
+------------------------------------+-----------------------------------------+
                                     |
                                     v
+------------------------------------------------------------------------------+
|  2. 複合搜尋輔助 (providers/composite.py)                                    |
|     - IG 3 層漏斗: L1 known_handles(0600+flock) -> L2 Business Discovery     |
|                    -> L3 CDP topsearch XHR / DOM (SQLite search_cache 900s)  |
|     - 外部併發: Bangumi + Wikipedia + Moegirl (5s Fail-Soft, 300ms Debounce) |
+------------------------------------+-----------------------------------------+
                                     |
                                     v
+------------------------------------------------------------------------------+
|  3. 嚴格校驗與文案渲染 (schemas.py + templates.py + verifier.py)             |
|     - Pydantic v2 strict=True, extra="forbid" + 錯誤信封                     |
|     - Jinja2 SandboxedEnvironment + StrictUndefined (禁殘留 { }，去重標籤)   |
|     - events_calendar.yaml 日期 / 別名 / EXIF 誤差 / 衝突標籤核對          |
+------------------------------------+-----------------------------------------+
                                     | (僅 FR-02~04 全通過才可 stage)
                                     v
+------------------------------------------------------------------------------+
|  4. 兩階段人工核可 (execution/router.py + storage/approvals.py + db.py)      |
|     - SQLite .runtime/darui.db (0600, WAL, FK=ON, busy_timeout=5000)         |
|     - stage_job(): 建 PENDING_APPROVAL + CSPRNG 32B confirm_token (存SHA256) |
|     - confirm_job(): BEGIN IMMEDIATE 原子核銷 (TTL 900s, payload_sha256)     |
|       ├─ dry_run=True  -> 轉檔/上傳模擬/清理 -> DRY_RUN_DONE (不寫 history)  |
|       ├─ ig_native     -> RUNNING(+600s lease) -> CDP -> SCHEDULED_ON_IG     |
|       └─ local_queue   -> SCHEDULED (交由 worker run-due 搶鎖執行)           |
+------------------------------------+-----------------------------------------+
                                     |
                                     v
+------------------------------------------------------------------------------+
|  5. 媒體前處理與混合雙軌執行 (media_prep.py + temp_storage.py + ig_graph / cdp)|
|     - Pillow + pillow-heif 唯讀原圖 -> 白底 sRGB JPEG (<= 8 MiB, 去 GPS)     |
|     - 阻擋非 dry_run 使用 LocalMockStorage (MOCK_STORAGE_NOT_PUBLISHABLE)    |
|     - 主軌: Graph API v22.0 (Bearer Header, 單圖/輪播兩階段輪詢 FINISHED)    |
|     - 補位: Chrome CDP :9222 (讀 ig_selectors.yaml, 遇驗證停 PAUSED_AUTH)    |
|     - finally: 強制 delete() 暫存 + 清理 .runtime/prepared/<job_id>/         |
+------------------------------------------------------------------------------+
```

## 2. Mermaid 核心流程圖

```mermaid
flowchart TD
    A["CLI / Textual TUI / launchd"] --> B["inbox_scanner + exif_reader (唯讀/脫敏GPS)"]
    B --> C["CompositeSearchProvider (L1/L2/L3 + Bangumi/Wiki)"]
    B --> D["schemas (strict=True) + templates (Sandbox) + verifier"]
    C --> D
    D -->|"通過 FR-02~04"| E["stage_job -> PENDING_APPROVAL + approval_token"]
    E --> F["confirm_job (BEGIN IMMEDIATE 原子核銷)"]
    F -->|"dry_run=True"| G["media_prep + TempStorage 模擬 -> DRY_RUN_DONE"]
    F -->|"ig_native"| H["CDP Adapter (strict schedule_button) -> SCHEDULED_ON_IG"]
    F -->|"local_queue"| I["SCHEDULED -> worker run-due 原子搶鎖"]
    I --> J["media_prep (<= 8 MiB JPEG) + TempMediaStorage"]
    J --> K{"Hybrid Execution Router"}
    K -->|"official_api"| L["Graph API v22.0 (Bearer Header)"]
    K -->|"allow_cdp_fallback=true & 暫態故障"| M["Chrome CDP :9222 (ig_selectors.yaml)"]
    K -->|"401/190/2FA/CAPTCHA"| N["PAUSED_AUTH_REQUIRED (禁降級/禁繞過)"]
    L --> O["PUBLISHED -> publish_history (repost_seq)"]
    M --> O
    L -.->|"finally"| P["delete() 暫存 + 清空 prepared/"]
    M -.->|"finally"| P
```

## 3. 容器化與健康探針

- **映像基礎**：`python:3.12-slim`（非 root `USER darui`）
- **健康端點**：`GET /healthz` → HTTP `200 OK`、`{"status": "ok", "service": "darui-updater", "version": "0.4.0"}`
- **入口**：`darui health-serve --host 0.0.0.0 --port 8080`

## 4. `v0.5.0` 正式雲端（R2 / S3）與實機驗收檢查清單

1. **設定環境變數（禁明文寫入 YAML）**
   ```bash
   export DARUI_S3_ACCESS_KEY_ID="<你的 R2/S3 Access Key ID>"
   export DARUI_S3_SECRET_ACCESS_KEY="<你的 R2/S3 Secret Access Key>"
   ```
2. **設定 `config/settings.yaml`（`extra="forbid"`，僅放非機密欄位）**
   ```yaml
   storage:
     endpoint_url: "https://<ACCOUNT_ID>.r2.cloudflarestorage.com"
     bucket: "darui-temp"
     region: "auto"
     public_base_url: null # 或填入公開 CDN 網域
     presign_ttl_seconds: 900
   execution:
     storage_backend: "r2" # "local_mock" | "r2" | "s3"
     allow_cdp_fallback: false
   ```
3. **初始化並驗證 IG 長效 Token（`0o600` + `flock`）**
   ```bash
   printf '%s' "$IG_LONG_LIVED_TOKEN" | .venv/bin/darui auth init \
     --ig-user-id "<IG_USER_ID>" --token-stdin --expires-in-days 60 --verify
   ```
4. **TUI `[H]` 健康探測與單筆實機發佈驗收**
   - 執行 `.venv/bin/darui tui`，按 `[H]` 確認：
     - `TempMediaStorage` 顯示 `s3_compatible [OK] (可發布)`
     - `Instagram Token` 顯示 `[OK]` 與剩餘天數（無明文洩漏）
   - 先發佈 1 筆單圖與 1 筆多圖輪播（含 `collaborator` / `user_tags`），核對 IG 貼文與 `ig_permalink`。
5. **確認零暫存殘留與孤兒回收**
   ```bash
   .venv/bin/darui storage cleanup-orphans --older-than-minutes 30
   ```
   - 預期 `scanned: 0, deleted: 0, failed: 0`，且 `.runtime/prepared/` 無殘留目錄。

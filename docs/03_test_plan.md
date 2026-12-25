# DaruiUpdater 測試計畫（Stage 3A）

> **對應規格**：[01_spec.md](file:///Users/yaru/Desktop/side-project/DaruiUpdater/docs/01_spec.md)（`v0.4.0-draft`）
> **閘門門檻**（[gates.yml](file:///Users/yaru/Desktop/side-project/DaruiUpdater/gates.yml)）：全域覆蓋率 `≥ 80%`、10 大核心模組各 `≥ 90%`、`EC-01`–`EC-62` 對應率 `100%`、R3 連續雙跑 0 Flaky、W4 獨立審查 0 `Critical`/`Important`。

## 1. 測試檔案與 AC / EC 追溯矩陣

| 測試檔案 | 涵蓋模組 | AC 對應 | EC 對應 |
| :--- | :--- | :--- | :--- |
| [test_schemas.py](file:///Users/yaru/Desktop/side-project/DaruiUpdater/tests/unit/test_schemas.py) | `src/darui/core/schemas.py`（核心） | `AC-06`–`AC-10`, `AC-39` | `EC-07`–`EC-10` |
| [test_guards.py](file:///Users/yaru/Desktop/side-project/DaruiUpdater/tests/unit/test_guards.py) | `src/darui/core/guards.py`（核心） | `AC-24`, `AC-35` | `EC-50`–`EC-52` |
| [test_exif_reader.py](file:///Users/yaru/Desktop/side-project/DaruiUpdater/tests/unit/test_exif_reader.py) | `src/darui/core/exif_reader.py`（核心） | `AC-01`, `AC-02` | `EC-03`, `EC-05`, `EC-06` |
| [test_inbox_scanner.py](file:///Users/yaru/Desktop/side-project/DaruiUpdater/tests/unit/test_inbox_scanner.py) | `src/darui/core/inbox_scanner.py`（核心） | `AC-01`–`AC-05` | `EC-01`–`EC-06` |
| [test_templates.py](file:///Users/yaru/Desktop/side-project/DaruiUpdater/tests/unit/test_templates.py) | `src/darui/core/templates.py`（核心） | `AC-11`–`AC-13` | `EC-11`–`EC-15` |
| [test_verifier.py](file:///Users/yaru/Desktop/side-project/DaruiUpdater/tests/unit/test_verifier.py) | `src/darui/core/verifier.py`（核心） | `AC-14`–`AC-16` | `EC-16`–`EC-21` |
| [test_media_prep.py](file:///Users/yaru/Desktop/side-project/DaruiUpdater/tests/unit/test_media_prep.py) | `src/darui/core/media_prep.py`（核心） | `AC-22`, `AC-24` | `EC-29`–`EC-31`, `EC-33`–`EC-35` |
| [test_temp_storage.py](file:///Users/yaru/Desktop/side-project/DaruiUpdater/tests/unit/test_temp_storage.py) | `src/darui/storage/temp_storage.py` | `AC-23` | `EC-32`, `EC-35` |
| [test_sqlite_storage.py](file:///Users/yaru/Desktop/side-project/DaruiUpdater/tests/unit/test_sqlite_storage.py) | `db.py`（核心）, `approvals.py`（核心）, `history.py` | `AC-25`, `AC-27`, `AC-29`, `AC-30` | `EC-36`, `EC-40`, `EC-41`, `EC-45`, `EC-49` |
| [test_providers.py](file:///Users/yaru/Desktop/side-project/DaruiUpdater/tests/unit/test_providers.py) | `known_handles.py`, `providers/*` | `AC-17`–`AC-21` | `EC-22`–`EC-28` |
| [test_ig_graph_client.py](file:///Users/yaru/Desktop/side-project/DaruiUpdater/tests/unit/test_ig_graph_client.py) | `src/darui/execution/ig_graph_client.py` | `AC-26`, `AC-34` | `EC-37`–`EC-39`, `EC-42`, `EC-53`–`EC-55` |
| [test_router.py](file:///Users/yaru/Desktop/side-project/DaruiUpdater/tests/integration/test_router.py) | `cdp_adapter.py`, `execution/router.py`（核心） | `AC-26`, `AC-28` | `EC-37`–`EC-39`, `EC-42` |
| [test_scheduler.py](file:///Users/yaru/Desktop/side-project/DaruiUpdater/tests/integration/test_scheduler.py) | `scheduler/*`, `cli.py` | `AC-31`–`AC-33` | `EC-43`, `EC-44`, `EC-46`–`EC-48` |
| [test_tui.py](file:///Users/yaru/Desktop/side-project/DaruiUpdater/tests/integration/test_tui.py) | `tui/app.py`, `tui/styles.tcss` | `AC-36`–`AC-38` | `EC-56`–`EC-62` |

## 2. 追溯覆蓋統計

- **AC 覆蓋**：`39 / 39`（100%）
- **EC 覆蓋**：`62 / 62`（100%）
- **Stage 2 審查回歸測試**：
  - `S2-001`：`test_inbox_scanner.py::test_db_path_already_posted_drafts_dir_and_calendar_lookup`（`sha256_prefix12` 草稿檔名一致）
  - `S2-002`：`test_router.py::test_s2_002_ig_native_does_not_fallback_to_share_button`（`ig_native` 缺 `schedule_button` 或缺 `schedule_success_toast` 必 Fail-Closed）
  - `S2-003`：`test_router.py::test_s2_003_dry_run_exception_marks_job_failed`（`_run_dry_run` 例外轉 `FAILED`）

## 3. 執行指令

```bash
.venv/bin/python tools/run_stage3b.py --round all
```

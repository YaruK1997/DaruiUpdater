"""
Antigravity `run_workflow` Orchestration Template: Stage 2 Parallel Worktree Dispatch + W4 Slice Review.
使用方式：在目標專案根目錄下透過 `run_workflow` 工具執行，將原本手動循環之階段 2 平行實作與 Gate 2 檢查程式化。
"""

import json
import subprocess
from pathlib import Path

ROOT = Path(WORKSPACES[0])


def run_router(*cli_args: str) -> tuple[int, dict]:
    proc = subprocess.run(
        ["python3", "tools/router.py", "--compact-out", *cli_args],
        cwd=str(ROOT),
        text=True,
        capture_output=True,
        check=False,
    )
    text = proc.stdout.strip()
    data = json.loads(text) if text.startswith("{") else {"raw": text[-1000:], "stderr": proc.stderr[-800:]}
    return proc.returncode, data


async def run_stage2_pipeline() -> None:
    phase("Stage 2: Next Parallel Batch")
    code, batch = run_router("next-batch")
    log(f"next-batch exit={code}, ready={batch.get('ready_count', 0)}")
    if code != 0 or not batch.get("ready_tasks"):
        log(f"Batch not ready or blocked: {batch}")
        return

    task_ids = [t["task_id"] for t in batch["ready_tasks"]]
    dispatched = []
    for tid in task_ids:
        d_code, d_info = run_router("dispatch", "--task-id", tid)
        log(f"dispatch {tid} -> exit={d_code}")
        if d_code == 10:
            dispatched.append(d_info)

    phase("Stage 2: Parallel W3_CODER Implementation")
    worker_results = await parallel(
        dispatched,
        lambda info: agent(
            prompt=(
                f"你是 W3_CODER。請閱讀 `{info['payload_in_file']}`（僅於 Worktree `{info['worktree_path']}` 工作），"
                "嚴守 scope_boundary 與 spec_slice 實作並執行 required_self_check_cmd，"
                f"完成後提交 `[vX.Y.Z]` commit 並寫入 `.scratch/payloads/{info['task_id']}_out.json`。"
            ),
            schema={
                "type": "object",
                "properties": {
                    "task_id": {"type": "string"},
                    "status": {"type": "string"},
                    "handover_summary": {"type": "string"},
                },
                "required": ["task_id", "status", "handover_summary"],
            },
            role=f"W3 Coder ({info['task_id']})",
            workspace="inherit",
            model=info.get("recommended_model", "inherit"),
        ),
    )

    phase("Stage 2: Collect & Auto-Merge Worktrees")
    for res in worker_results:
        tid = res["task_id"]
        c_code, c_info = run_router("collect", "--task-id", tid)
        log(f"collect {tid} -> exit={c_code}, info={c_info.get('status')}")
        if c_code == 11:
            fixer_file = c_info["fixer_payload_file"]
            await agent(
                prompt=(
                    f"你是 W3_MERGE_FIXER。請讀取 `{fixer_file}` 消解合併衝突，"
                    "保留雙方 AC/EC 邏輯並執行整合測試。"
                ),
                schema={"type": "string"},
                role=f"Merge Fixer ({tid})",
                workspace="inherit",
                model="inherit",
            )

    phase("Stage 2: W4 Clean-Room Slice Review")
    r_code, r_info = run_router("prepare-review", "--stage", "2")
    log(f"prepare-review --stage 2 -> exit={r_code}")
    if r_code == 12:
        batches = r_info.get("suggested_file_batches", [])
        await pipeline(
            batches,
            lambda b: agent(
                prompt=(
                    f"你是乾淨上下文 W4_REVIEWER_TESTER。先執行 `{b['suggested_cmd']}`，"
                    "再依輸出的 *_review_in.json 逐項核對 AC/EC/NFR 與增量 git diff，回報嚴重缺陷或 PASS。"
                ),
                schema={"type": "string"},
                role=f"W4 Gate2 Batch {b['batch_index']}",
                workspace="inherit",
                model=r_info.get("recommended_model", "pro"),
            ),
        )
    elif r_code == 10:
        verdict = await agent(
            prompt=(
                f"你是乾淨上下文 W4_REVIEWER_TESTER。請讀取 `{r_info['payload_in_file']}`，"
                "嚴禁整檔盲讀超預算文件，僅依 spec_slice 與 incremental_diff 完成 Gate 2 對齊審查。"
            ),
            schema={"type": "string"},
            role="W4 Gate2 Reviewer",
            workspace="inherit",
            model=r_info.get("recommended_model", "pro"),
        )
        log(f"Gate 2 verdict: {verdict}")


await run_stage2_pipeline()

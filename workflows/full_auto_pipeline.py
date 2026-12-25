"""
Antigravity `run_workflow` Orchestration Template: Full Auto Unattended End-to-End Loop (Stage 2 -> Stage 5).
將 Stage 2 平行派發/合併/自動審查至 Stage 3B -> CP-3 -> Stage 4 -> CP-4 -> Stage 5 -> finalize-auto
收斂進單次 `run_workflow` 執行，使 L1 Brain 僅需 1 輪呼叫，避免 35+ 輪 O(n^2) 滾動膨脹。
"""

import json
import subprocess
from pathlib import Path

ROOT = Path(WORKSPACES[0])


def run_cmd(cmd: list[str]) -> tuple[int, dict]:
    proc = subprocess.run(cmd, cwd=str(ROOT), text=True, capture_output=True, check=False)
    text = proc.stdout.strip()
    if text.startswith("{"):
        try:
            return proc.returncode, json.loads(text)
        except json.JSONDecodeError:
            pass
    return proc.returncode, {"stdout": text[-1500:], "stderr": proc.stderr[-1000:]}


def run_router(*cli_args: str) -> tuple[int, dict]:
    return run_cmd(["python3", "tools/router.py", "--compact-out", *cli_args])


async def run_slice_review(stage: str) -> tuple[bool, str]:
    rev_code, rev_info = run_router("prepare-review", "--stage", stage)
    if rev_code == 12:
        batches = rev_info.get("suggested_file_batches", [])
        if not batches:
            return False, f"Stage {stage} review exceeded budget without file batches: {rev_info.get('action')}"
        verdicts = await pipeline(
            batches,
            lambda b: agent(
                prompt=(
                    f"你是乾淨上下文 W4_REVIEWER_TESTER。先執行 `{b['suggested_cmd']}`，"
                    "再依輸出的 *_review_in.json 逐項核對 AC/EC/NFR 與增量 git diff，"
                    "回報 PASS 或阻擋性缺陷（<= 200 tokens）。"
                ),
                schema={"type": "string"},
                role=f"W4 S{stage} Batch {b.get('batch_index', 0)}",
                workspace="inherit",
                model=rev_info.get("recommended_model", "pro"),
            ),
        )
        return True, f"Stage {stage} batched review done ({len(verdicts)} batches)."

    if rev_code == 10:
        verdict = await agent(
            prompt=(
                f"你是乾淨上下文 W4_REVIEWER_TESTER。請讀取 `{rev_info['payload_in_file']}`，"
                "嚴禁整檔盲讀超預算文件，僅依 spec_slice 與 incremental_diff 完成審查。"
                + (
                    "將 review_request_alignment 欄位與 findings 寫入 `.scratch/review/review_result.json`。"
                    if stage == "3B"
                    else "回報 PASS 或阻擋性缺陷（<= 200 tokens）。"
                )
            ),
            schema={"type": "string"},
            role=f"W4 S{stage} Reviewer",
            workspace="inherit",
            model=rev_info.get("recommended_model", "pro"),
        )
        return True, f"Stage {stage} review done: {str(verdict)[:200]}"

    if rev_code == 0:
        return True, f"Stage {stage} review skipped (no changes)."
    return False, f"Stage {stage} prepare-review failed exit={rev_code}: {rev_info.get('error') or rev_info.get('action')}"


async def run_full_auto_pipeline() -> None:
    phase("Stage 2: Parallel Worktree Loop & Gate 2 Review")
    max_rounds = 12
    for _ in range(max_rounds):
        code, batch = run_router("next-batch")
        ready = batch.get("ready_tasks") or []
        if code != 0:
            log(f"HALT: next-batch exit={code} info={batch}")
            return
        if not ready:
            break

        dispatched = []
        for t in ready:
            tid = t["task_id"]
            d_code, d_info = run_router("dispatch", "--task-id", tid)
            if d_code == 10:
                dispatched.append(d_info)
            else:
                log(f"HALT: dispatch {tid} exit={d_code} info={d_info}")
                return

        worker_results = await parallel(
            dispatched,
            lambda info: agent(
                prompt=(
                    f"你是 W3_CODER。閱讀 `{info['payload_in_file']}`（僅於 Worktree `{info['worktree_path']}` 工作），"
                    "嚴守 scope_boundary 實作並執行 required_self_check_cmd，"
                    f"完成後在 wt/{info['task_id']} 提交 `[vX.Y.Z]` commit 並寫入 `.scratch/payloads/{info['task_id']}_out.json`（handover_summary <= 250 tokens）。"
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

        for res in worker_results:
            tid = res["task_id"]
            c_code, c_info = run_router("collect", "--task-id", tid)
            if c_code == 11:
                await agent(
                    prompt=(
                        f"你是 W3_MERGE_FIXER。讀取 `{c_info['fixer_payload_file']}` 消解合併衝突，"
                        "保留雙方 AC/EC 邏輯並執行整合測試。"
                    ),
                    schema={"type": "string"},
                    role=f"Merge Fixer ({tid})",
                    workspace="inherit",
                    model="inherit",
                )
            elif c_code != 0:
                log(f"HALT: collect {tid} exit={c_code} info={c_info}")
                return

    s2_ok, s2_msg = await run_slice_review("2")
    if not s2_ok:
        log(f"HALT: {s2_msg}")
        return
    run_router("checkpoint-create", "--name", "CP-2", "--stage", "STAGE_2", "--note", "Stage 2 Gate 2 passed")
    run_router("compact-stage", "--stage", "STAGE_2")

    phase("Stage 3B: Deterministic Tests + R3 Review Slice")
    s3_rev_ok, s3_rev_msg = await run_slice_review("3B")
    if not s3_rev_ok:
        log(f"HALT: {s3_rev_msg}")
        return

    s3_code, s3_out = run_cmd(["python3", "tools/run_stage3b.py", "--round", "all"])
    if s3_code != 0:
        _, route_3b = run_router("route-gate", "--stage", "3B", "--exit-code", str(s3_code), "--mode", "full-auto")
        log(f"HALT: Stage 3B exit={s3_code} route={route_3b}")
        return

    run_router("checkpoint-create", "--name", "CP-3", "--stage", "STAGE_3B", "--note", "Stage 3B Exit 0")
    run_router("compact-stage", "--stage", "STAGE_3B")

    phase("Stage 4: Deterministic Security Gate")
    s4_code, s4_out = run_cmd(["python3", "tools/run_stage4.py"])
    if s4_code != 0:
        _, route_4 = run_router("route-gate", "--stage", "4", "--exit-code", str(s4_code), "--mode", "full-auto")
        log(f"HALT: Stage 4 exit={s4_code} route={route_4}")
        return

    run_router("checkpoint-create", "--name", "CP-4", "--stage", "STAGE_4", "--note", "Stage 4 Exit 0")
    run_router("compact-stage", "--stage", "STAGE_4")

    phase("Stage 5 & Finalize Auto")
    fin_code, fin_out = run_router("finalize-auto", "--goal-active")
    summary = {
        "status": "DONE" if fin_code == 0 else "HALT",
        "stage2": s2_msg,
        "stage3b": f"exit={s3_code}",
        "stage4": f"exit={s4_code}",
        "finalize_exit": fin_code,
        "finalize_status": fin_out.get("status"),
    }
    log(json.dumps(summary, ensure_ascii=False, separators=(",", ":")))


await run_full_auto_pipeline()

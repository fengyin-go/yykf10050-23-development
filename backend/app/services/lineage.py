"""标注沿革、归档/恢复与复验登记的共享领域逻辑。

数据都落在通用模块仓库里，各自独立成模块：

- ``sample_label``  生效标签台账：一条标签一行，带标签状态与原标签依据，
  标签被纠正后旧标签保留为「已作废」，归档后变为「已归档」，永不物理删除。
- ``label_event``   只追加的标注沿革事件流，每次实际生效的变更都留痕。
- ``label_archive`` 归档批次：两阶段提交，中断后保留断点，重试可续跑，
  已完成批次还能把标签恢复到归档前状态。
- ``revalidation``  复验登记：纠错确认后针对同一片段登记，可逐项定位原始等级。

普通跨模块写操作通过 ``store.bulk_edit`` 并入同一可重入事务，要么全部生效要么
全部回滚；归档这类需要分步持久化断点的流程改用 ``store.standalone_edit``，
每个标签独立连接、独立提交，后续步骤故障不会回滚前面已落库的标签和批次断点。
"""
from __future__ import annotations

from typing import Any

from app.store import now_ts, store

SAMPLE_LABEL = "sample_label"
LABEL_EVENT = "label_event"
LABEL_ARCHIVE = "label_archive"
REVALIDATION = "revalidation"

# 标签生命周期状态。
LABEL_ACTIVE = "生效"
LABEL_VOIDED = "已作废"
LABEL_ARCHIVED = "已归档"

# 归档批次状态。
ARCHIVE_RUNNING = "进行中"
ARCHIVE_INTERRUPTED = "已中断"
ARCHIVE_DONE = "已完成"


class ArchiveFault(RuntimeError):
    """模拟归档中断（进程失败/下游异常），用于验证断点恢复。"""


# 测试注入点：处理完第 N 个标签后抛出故障；None 表示不注入。
_fault_after: int | None = None


def set_archive_fault(after_step: int | None) -> None:
    global _fault_after
    _fault_after = after_step


def _next_id(rows: list[dict[str, Any]]) -> int:
    return max((int(row.get("id", 0)) for row in rows), default=0) + 1


def _fixed_row(**values: Any) -> dict[str, Any]:
    """沿革类记录不允许通用动作改写，统一标记为已确认的只读台账行。"""
    return {"status": "已确认", "pending": False, "abnormal": False, **values}


def _emit(snapshot: dict[str, list[dict[str, Any]]], event_type: str, **values: Any) -> dict[str, Any]:
    """向只追加事件流写入一条标注沿革事件。"""
    rows = snapshot[LABEL_EVENT]
    sample_code = values.pop("样本编号", None)
    if sample_code is None and values.get("sample_id") is not None:
        label = next(
            (
                row
                for row in snapshot.get(SAMPLE_LABEL, [])
                if row.get("sample_id") == values.get("sample_id")
            ),
            None,
        )
        sample_code = label.get("样本编号") if label else None
    payload = {
        "样本编号": sample_code,
        "关联验收": None,
        **values,
    }
    event = _fixed_row(
        id=_next_id(rows),
        时间=now_ts(),
        事件类型=event_type,
        **payload,
    )
    rows.append(event)
    return event


def record_acceptance_event(
    snapshot: dict[str, list[dict[str, Any]]],
    *,
    model_id: int,
    model_version: str,
    adopted_count: int,
) -> dict[str, Any]:
    """模型验收事件：记录哪个验收实际采用了哪些生效标签（数量与快照在模型行）。"""
    return _emit(
        snapshot,
        "模型验收",
        sample_id=None,
        标签id=None,
        原标签值=None,
        新标签值=None,
        来源=model_version,
        关联纠错=None,
        关联归档批次=None,
        关联评估=None,
        关联验收=model_id,
        备注=f"模型 {model_version} 验收采用 {adopted_count} 个生效标签",
    )


def active_labels(snapshot: dict[str, list[dict[str, Any]]] | None = None) -> list[dict[str, Any]]:
    """当前生效标签：模型验收只能取这里，已作废/已归档标签一律排除。"""
    rows = snapshot[SAMPLE_LABEL] if snapshot else store.rows(SAMPLE_LABEL)
    return [row for row in rows if row.get("标签状态") == LABEL_ACTIVE]


def active_label_for_sample(
    snapshot: dict[str, list[dict[str, Any]]], sample_id: int
) -> dict[str, Any] | None:
    return next(
        (
            row
            for row in snapshot[SAMPLE_LABEL]
            if row.get("sample_id") == sample_id and row.get("标签状态") == LABEL_ACTIVE
        ),
        None,
    )


def labels_for_sample(
    snapshot: dict[str, list[dict[str, Any]]], sample_id: int
) -> list[dict[str, Any]]:
    """同一片段的完整标签链（含已作废、已归档），按 id 排序即沿革顺序。"""
    return sorted(
        (row for row in snapshot[SAMPLE_LABEL] if row.get("sample_id") == sample_id),
        key=lambda row: row["id"],
    )


def adopt_label(
    snapshot: dict[str, list[dict[str, Any]]],
    *,
    sample: dict[str, Any],
    label_value: str,
    source: str,
    basis: dict[str, Any] | None = None,
    feedback_id: int | None = None,
    reason: str = "",
) -> dict[str, Any]:
    """登记一条生效标签。模型验收采用人工标注或首次确认都走这里，原标签依据一并固化。"""
    rows = snapshot[SAMPLE_LABEL]
    previous = active_label_for_sample(snapshot, sample["id"])
    label = _fixed_row(
        id=_next_id(rows),
        sample_id=sample["id"],
        样本编号=sample.get("样本编号", ""),
        条款原文=sample.get("条款原文", ""),
        标签值=label_value,
        标签状态=LABEL_ACTIVE,
        来源=source,
        原标签依据=basis or {},
        纠错编号=feedback_id,
        前序标签=previous["id"] if previous else None,
        生效时间=now_ts(),
        作废时间=None,
        归档时间=None,
        归档批次=None,
        归档前状态=None,
    )
    rows.append(label)
    _emit(
        snapshot,
        "标签登记",
        sample_id=sample["id"],
        标签id=label["id"],
        原标签值=None,
        新标签值=label_value,
        来源=source,
        关联纠错=feedback_id,
        关联归档批次=None,
        关联评估=(basis or {}).get("评估id"),
        备注=reason,
    )
    return label


def apply_correction(
    snapshot: dict[str, list[dict[str, Any]]],
    *,
    sample: dict[str, Any],
    new_label: str,
    source: str,
    feedback_id: int | None = None,
    reason: str = "",
) -> tuple[dict[str, Any] | None, str]:
    """确认一次纠错：旧生效标签作废、新标签生效，原标签依据沿标签链继续传递。

    返回 ``(新标签, 消息)``；找不到生效标签或新旧值相同时拒绝，避免产生空沿革。
    """
    old = active_label_for_sample(snapshot, sample["id"])
    if old is None:
        return None, "该样本没有生效标签，无法纠错；请先登记标签"
    if old.get("标签值") == new_label:
        return None, f"纠错结果与当前生效标签一致（{new_label}），未产生实际变更"
    old["标签状态"] = LABEL_VOIDED
    old["作废时间"] = now_ts()
    label = adopt_label(
        snapshot,
        sample=sample,
        label_value=new_label,
        source=source,
        basis=old.get("原标签依据") or {},
        feedback_id=feedback_id,
        reason=reason,
    )
    _emit(
        snapshot,
        "标签纠正",
        sample_id=sample["id"],
        标签id=label["id"],
        原标签值=old.get("标签值"),
        新标签值=new_label,
        来源=source,
        关联纠错=feedback_id,
        关联归档批次=None,
        关联评估=(old.get("原标签依据") or {}).get("评估id"),
        备注=reason,
    )
    return label, f"标签已由「{old.get('标签值')}」纠正为「{new_label}」"


def register_revalidation(
    snapshot: dict[str, list[dict[str, Any]]],
    *,
    sample: dict[str, Any],
    original_grade: str,
    current_label: str,
    feedback_id: int | None,
    acceptance_ids: list[int],
    assessment: dict[str, Any] | None,
    owner: str = "",
) -> dict[str, Any]:
    """针对同一片段登记复验，固化原始等级与原始评估定位，形成当前待复验范围。"""
    rows = snapshot[REVALIDATION]
    entry = _fixed_row(
        id=_next_id(rows),
        复验编号=f"REV-{_next_id(rows):04d}",
        关联样本=sample["id"],
        样本编号=sample.get("样本编号", ""),
        条款原文=sample.get("条款原文", ""),
        原始等级=original_grade,
        当前标签=current_label,
        关联纠错=feedback_id,
        关联验收=acceptance_ids,
        原始评估定位=assessment or {},
        负责人=owner,
        附注="",
        status="待复验",
        pending=True,
    )
    rows.append(entry)
    _emit(
        snapshot,
        "复验登记",
        sample_id=sample["id"],
        标签id=None,
        原标签值=original_grade,
        新标签值=current_label,
        来源="纠错反馈",
        关联纠错=feedback_id,
        关联归档批次=None,
        关联评估=(assessment or {}).get("评估id"),
        备注=f"待复验范围含历史验收 {acceptance_ids}",
    )
    return entry


def start_archive(sample_id: int) -> tuple[dict[str, Any] | None, str]:
    """为指定样本发起归档：先持久化批次（阶段一），再逐标签提交（阶段二）。

    批次创建与每个标签处理都是独立事务，中断时批次断点和已归档标签都已落库，
    不会随故障回滚；重试时只处理批次里剩余的标签。
    """
    # 阶段一：单独事务持久化归档批次，即便后续阶段崩溃，断点仍然可查可续跑。
    with store.standalone_edit([SAMPLE_LABEL, LABEL_ARCHIVE, LABEL_EVENT]) as snapshot:
        # 归档对象是被纠正取代的旧标签（已作废）；当前生效标签保持活跃，
        # 新模型验收仍可正常采用，已作废标签则不会再被当作活跃样本。
        target = [
            row
            for row in snapshot[SAMPLE_LABEL]
            if row.get("sample_id") == sample_id
            and row.get("标签状态") == LABEL_VOIDED
        ]
        if not target:
            return None, "该样本没有已作废的旧标签可归档（生效标签保持活跃，不在归档范围）"
        archive_rows = snapshot[LABEL_ARCHIVE]
        next_id = _next_id(archive_rows)
        batch = _fixed_row(
            id=next_id,
            归档编号=f"ARC-{next_id:04d}",
            sample_id=sample_id,
            样本编号=target[0].get("样本编号", ""),
            标签状态=ARCHIVE_RUNNING,
            目标标签=[row["id"] for row in target],
            已处理标签=[],
            待处理标签=[row["id"] for row in target],
            发起时间=now_ts(),
            中断时间=None,
            完成时间=None,
            失败原因="",
            status=ARCHIVE_RUNNING,
            pending=True,
        )
        archive_rows.append(batch)
        batch_id = batch["id"]

    # 阶段二：逐标签独立事务提交，故障只会停在断点上而不会抹掉阶段一。
    try:
        _process_archive(batch_id, done=0)
    except ArchiveFault as exc:
        _mark_interrupted(batch_id, str(exc))
        return store.find(LABEL_ARCHIVE, batch_id), f"归档中断：{exc}，可执行「归档重试」续跑"
    return store.find(LABEL_ARCHIVE, batch_id), "归档完成"


def _process_archive(batch_id: int, *, done: int) -> None:
    """逐标签独立事务归档，故障注入点在每个标签提交之后。"""
    batch = store.find(LABEL_ARCHIVE, batch_id)
    remaining = list(batch["待处理标签"])
    step = done
    for label_id in remaining:
        with store.standalone_edit([SAMPLE_LABEL, LABEL_ARCHIVE, LABEL_EVENT]) as snapshot:
            current_batch = next(
                row for row in snapshot[LABEL_ARCHIVE] if row["id"] == batch_id
            )
            label = next(
                row for row in snapshot[SAMPLE_LABEL] if row["id"] == label_id
            )
            if label.get("标签状态") == LABEL_ARCHIVED:
                current_batch["待处理标签"].remove(label_id)
                if label_id not in current_batch["已处理标签"]:
                    current_batch["已处理标签"].append(label_id)
                continue
            label["归档前状态"] = label["标签状态"]
            label["标签状态"] = LABEL_ARCHIVED
            label["归档时间"] = now_ts()
            label["归档批次"] = batch_id
            current_batch["待处理标签"].remove(label_id)
            current_batch["已处理标签"].append(label_id)
            _emit(
                snapshot,
                "标签归档",
                sample_id=label.get("sample_id"),
                标签id=label_id,
                原标签值=label.get("标签值"),
                新标签值=None,
                来源=label.get("来源", ""),
                关联纠错=label.get("纠错编号"),
                关联归档批次=batch_id,
                关联评估=(label.get("原标签依据") or {}).get("评估id"),
                备注=f"标签 {label_id} 归档，原标签依据保留",
            )
        step += 1
        if _fault_after is not None and step == _fault_after:
            raise ArchiveFault(f"归档批次 {batch_id} 处理到第 {step} 个标签时中断")

    with store.standalone_edit([LABEL_ARCHIVE, LABEL_EVENT]) as snapshot:
        current_batch = next(
            row for row in snapshot[LABEL_ARCHIVE] if row["id"] == batch_id
        )
        current_batch["标签状态"] = ARCHIVE_DONE
        current_batch["status"] = ARCHIVE_DONE
        current_batch["pending"] = False
        current_batch["完成时间"] = now_ts()
        current_batch["失败原因"] = ""
        _emit(
            snapshot,
            "归档完成",
            sample_id=current_batch.get("sample_id"),
            标签id=None,
            原标签值=None,
            新标签值=None,
            来源="归档批次",
            关联纠错=None,
            关联归档批次=batch_id,
            关联评估=None,
            备注=f"批次 {current_batch['归档编号']} 完成，共 {len(current_batch['已处理标签'])} 个标签",
        )


def _mark_interrupted(batch_id: int, reason: str) -> None:
    with store.standalone_edit([LABEL_ARCHIVE, LABEL_EVENT]) as snapshot:
        batch = next(row for row in snapshot[LABEL_ARCHIVE] if row["id"] == batch_id)
        batch["标签状态"] = ARCHIVE_INTERRUPTED
        batch["status"] = ARCHIVE_INTERRUPTED
        batch["中断时间"] = now_ts()
        batch["失败原因"] = reason
        _emit(
            snapshot,
            "归档中断",
            sample_id=batch.get("sample_id"),
            标签id=None,
            原标签值=None,
            新标签值=None,
            来源="归档批次",
            关联纠错=None,
            关联归档批次=batch_id,
            关联评估=None,
            备注=reason,
        )


def retry_archive(batch_id: int) -> tuple[dict[str, Any] | None, str]:
    """从中断点续跑：只处理批次里仍挂在「待处理标签」上的标签。"""
    batch = store.find(LABEL_ARCHIVE, batch_id)
    if batch is None:
        return None, f"归档批次 {batch_id} 不存在"
    if batch["标签状态"] == ARCHIVE_DONE:
        return batch, "该归档批次已完成，无需重试"
    with store.standalone_edit([LABEL_ARCHIVE, LABEL_EVENT]) as snapshot:
        current = next(row for row in snapshot[LABEL_ARCHIVE] if row["id"] == batch_id)
        current["标签状态"] = ARCHIVE_RUNNING
        current["status"] = ARCHIVE_RUNNING
        current["pending"] = True
        current["失败原因"] = ""
        _emit(
            snapshot,
            "归档恢复",
            sample_id=current.get("sample_id"),
            标签id=None,
            原标签值=None,
            新标签值=None,
            来源="归档批次",
            关联纠错=None,
            关联归档批次=batch_id,
            关联评估=None,
            备注=f"续跑剩余 {len(current['待处理标签'])} 个标签",
        )
    done = len(batch["已处理标签"])
    try:
        _process_archive(batch_id, done=done)
    except ArchiveFault as exc:
        _mark_interrupted(batch_id, str(exc))
        return store.find(LABEL_ARCHIVE, batch_id), f"归档再次中断：{exc}"
    return store.find(LABEL_ARCHIVE, batch_id), "归档重试完成"


def restore_archive(batch_id: int) -> tuple[dict[str, Any] | None, str]:
    """把已完成批次里的标签恢复到归档前状态，恢复后原标签依据仍可逐项定位。"""
    with store.standalone_edit([SAMPLE_LABEL, LABEL_ARCHIVE, LABEL_EVENT]) as snapshot:
        batch = next(
            (row for row in snapshot[LABEL_ARCHIVE] if row["id"] == batch_id), None
        )
        if batch is None:
            return None, f"归档批次 {batch_id} 不存在"
        if batch["标签状态"] != ARCHIVE_DONE:
            return None, f"批次状态为「{batch['标签状态']}」，只有已完成批次可恢复"
        restored = []
        for label_id in batch["已处理标签"]:
            label = next(
                row for row in snapshot[SAMPLE_LABEL] if row["id"] == label_id
            )
            label["标签状态"] = label.get("归档前状态") or LABEL_VOIDED
            label["归档时间"] = None
            label["归档批次"] = None
            restored.append(label_id)
            _emit(
                snapshot,
                "标签恢复",
                sample_id=label.get("sample_id"),
                标签id=label_id,
                原标签值=LABEL_ARCHIVED,
                新标签值=label["标签状态"],
                来源=label.get("来源", ""),
                关联纠错=label.get("纠错编号"),
                关联归档批次=batch_id,
                关联评估=(label.get("原标签依据") or {}).get("评估id"),
                备注="标签恢复，原标签依据保持可查",
            )
        batch["标签状态"] = "已恢复"
        batch["status"] = "已恢复"
        batch["pending"] = False
        return batch, f"已恢复 {len(restored)} 个标签到归档前状态"


def lineage_overview(sample_id: int) -> dict[str, Any]:
    """单个样本的办理路径：标签链 + 沿革事件 + 归档批次 + 复验登记。"""
    with closing_reads() as snapshot:
        return {
            "sample_id": sample_id,
            "标签链": labels_for_sample(snapshot, sample_id),
            "沿革事件": [
                event
                for event in snapshot[LABEL_EVENT]
                if event.get("sample_id") == sample_id
            ],
            "归档批次": [
                row
                for row in snapshot[LABEL_ARCHIVE]
                if row.get("sample_id") == sample_id
            ],
            "复验登记": [
                row
                for row in snapshot[REVALIDATION]
                if row.get("关联样本") == sample_id
            ],
        }


def closing_reads() -> _SnapshotReader:
    return _SnapshotReader()


class _SnapshotReader:
    """只读快照上下文：一次性把沿革相关模块读进同一个字典，保证核对时视图一致。"""

    def __enter__(self) -> dict[str, list[dict[str, Any]]]:
        self._token_modules = (SAMPLE_LABEL, LABEL_EVENT, LABEL_ARCHIVE, REVALIDATION)
        return {module: store.rows(module) for module in self._token_modules}

    def __exit__(self, *exc: object) -> None:
        return None

"""训练样本领域服务。

样本本身仍走通用登记/列表骨架；标注纠正后的持久沿革不写在样本行上，
而是落到 :mod:`app.services.lineage` 的生效标签台账与只追加事件流。
本服务只负责把样本确认、归档/恢复动作转发到统一办理路径。
"""
from __future__ import annotations

from typing import Any

from app.services import lineage
from app.services.base import BaseModuleService
from app.store import store


class TrainDataService(BaseModuleService):
    MODULE = "train_data"
    ENTITY = "训练样本"
    OPERATION_TERM = "样本确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["样本编号", "条款原文", "标注结果", "关联评估", "标注人员", "负责人", "附注"]
    REQUIRED_FIELDS = ["样本编号", "条款原文", "标注结果"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回", "归档中", "已归档"]
    ACTION_RULES = {
        "样本确认": "已确认",
        "提交确认": "待确认",
        "撤回记录": "已撤回",
        "归档标签": "归档中",
        "归档重试": "归档中",
        "恢复标签": "已确认",
    }
    NEGATIVE_ACTIONS = ["撤回记录"]
    # 归档类动作由 lineage 两阶段流程自己维护批次状态，样本行不保留 pending。
    NON_PENDING_ACTIONS = {"归档标签", "归档重试", "恢复标签"}

    def is_pending(self, target_status: str, action: str) -> bool:
        if action in self.NON_PENDING_ACTIONS:
            return False
        return super().is_pending(target_status, action)

    def run_action(
        self,
        entry_id: int,
        action: str,
        values: dict[str, Any] | None = None,
        remark: str | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        if action == "归档标签":
            batch, message = lineage.start_archive(entry_id)
            if batch is None:
                return None, message
            sample = store.find(self.MODULE, entry_id)
            if sample is not None:
                with store.edit(self.MODULE):
                    current = store.find(self.MODULE, entry_id)
                    current["status"] = (
                        "归档中" if batch["标签状态"] == lineage.ARCHIVE_INTERRUPTED else "已归档"
                    )
                    current["pending"] = current["status"] == "归档中"
                    current["关联归档批次"] = batch["id"]
                sample = store.find(self.MODULE, entry_id)
            return sample, message
        if action == "归档重试":
            sample = store.find(self.MODULE, entry_id)
            batch_id = (sample or {}).get("关联归档批次")
            if batch_id is None:
                return None, "该样本没有进行中的归档批次，无法重试"
            batch, message = lineage.retry_archive(batch_id)
            if batch is None:
                return None, message
            with store.edit(self.MODULE):
                current = store.find(self.MODULE, entry_id)
                current["status"] = (
                    "归档中" if batch["标签状态"] == lineage.ARCHIVE_INTERRUPTED else "已归档"
                )
                current["pending"] = current["status"] == "归档中"
            return store.find(self.MODULE, entry_id), message
        if action == "恢复标签":
            sample = store.find(self.MODULE, entry_id)
            batch_id = (sample or {}).get("关联归档批次")
            if batch_id is None:
                return None, "该样本没有可恢复的归档批次"
            batch, message = lineage.restore_archive(batch_id)
            if batch is None:
                return None, message
            with store.edit(self.MODULE):
                current = store.find(self.MODULE, entry_id)
                current["status"] = "已确认"
                current["pending"] = False
            return store.find(self.MODULE, entry_id), message
        return super().run_action(entry_id, action, values, remark)

    def _run_action(self, entry_id, action, values=None, remark=None):
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        if action == "样本确认":
            # 确认即把人工标注登记为该片段的生效标签，并固化原标签依据（原始评估）。
            with store.bulk_edit(
                [self.MODULE, lineage.SAMPLE_LABEL, lineage.LABEL_EVENT, "risk_result"]
            ) as snapshot:
                current = next(
                    row for row in snapshot[self.MODULE] if row["id"] == entry_id
                )
                current["status"] = "已确认"
                current["pending"] = False
                basis = self._basis_for(current, snapshot["risk_result"])
                current["原标签依据"] = basis
                label = lineage.adopt_label(
                    snapshot,
                    sample=current,
                    label_value=str(current.get("标注结果") or ""),
                    source="人工标注",
                    basis=basis,
                    reason=remark or "样本确认，人工标注成为生效标签",
                )
                current["生效标签"] = label["id"]
            return store.find(self.MODULE, entry_id), "训练样本已确认，生效标签与原标签依据已登记"
        return super()._run_action(entry_id, action, values, remark)

    @staticmethod
    def _basis_for(sample: dict[str, Any], risk_rows: list[dict[str, Any]]) -> dict[str, Any]:
        """原标签依据：优先用样本显式填写的「关联评估」定位，其次按条款原文匹配。

        定位结果（评估 id、编号、原始等级、置信度）固化进标签，归档/恢复后仍可逐项追溯。
        """
        ref = str(sample.get("关联评估") or "").strip()
        matched = None
        if ref:
            matched = next(
                (row for row in risk_rows if str(row.get("id")) == ref
                 or str(row.get("评估编号", "")) == ref),
                None,
            )
        text = sample.get("条款原文", "")
        if matched is None and text:
            matched = next(
                (
                    row
                    for row in risk_rows
                    if row.get("条款编号") and row.get("条款编号") in text
                ),
                None,
            )
        if matched is None and text:
            matched = next(
                (
                    row
                    for row in risk_rows
                    if str(row.get("风险等级", "")) in text
                ),
                None,
            )
        if matched is None:
            return {
                "依据类型": "人工直接标注",
                "评估id": None,
                "评估编号": ref or None,
                "原始等级": sample.get("标注结果"),
                "置信度值": None,
            }
        return {
            "依据类型": "风险评估",
            "评估id": matched["id"],
            "评估编号": matched.get("评估编号"),
            "条款编号": matched.get("条款编号"),
            "原始等级": matched.get("风险等级"),
            "置信度值": matched.get("置信度值"),
        }

    def after_create(self, entry, values=None):
        entry["生效标签"] = None
        entry["关联归档批次"] = None
        entry["原标签依据"] = {}

    def lineage(self, entry_id: int) -> dict[str, Any] | None:
        if self.get_entry(entry_id) is None:
            return None
        return lineage.lineage_overview(entry_id)

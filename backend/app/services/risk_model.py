"""风险模型领域服务。

模型确认就是一次模型验收：验收瞬间把当时的**生效标签**连同原标签依据
（对应哪个风险评估、原始等级）固化为不可变快照写进模型行。之后标签被
纠正、作废或归档，历史验收行仍与采用时的资料一致，刷新/重新进入工作台
读到的都是同一份快照。已作废、已归档标签永远不会进入新验收。
"""
from __future__ import annotations

from typing import Any

from app.services import lineage
from app.services.base import BaseModuleService
from app.store import now_ts, store


class RiskModelService(BaseModuleService):
    MODULE = "risk_model"
    ENTITY = "风险模型"
    OPERATION_TERM = "模型确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["模型版本", "训练样本", "准确率值", "部署日期", "负责人", "附注"]
    REQUIRED_FIELDS = ["模型版本", "训练样本", "准确率值"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"模型确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def after_create(self, entry, values=None):
        entry["验收快照"] = None
        entry["验收时间"] = None

    def _run_action(self, entry_id, action, values=None, remark=None):
        if action != "模型确认":
            return super()._run_action(entry_id, action, values, remark)
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        with store.bulk_edit(
            [self.MODULE, lineage.SAMPLE_LABEL, lineage.LABEL_EVENT]
        ) as snapshot:
            model = next(row for row in snapshot[self.MODULE] if row["id"] == entry_id)
            active = lineage.active_labels(snapshot)
            if not active:
                return None, "当前没有任何生效标签，无法验收；请先确认训练样本"
            snapshot_rows = [self._freeze_label(row) for row in active]
            model["status"] = "已确认"
            model["pending"] = False
            model["abnormal"] = False
            model["验收时间"] = now_ts()
            model["验收快照"] = {
                "验收编号": f"ACC-{entry_id:04d}",
                "验收时间": model["验收时间"],
                "采用标签数": len(snapshot_rows),
                "排除标签状态": [lineage.LABEL_VOIDED, lineage.LABEL_ARCHIVED],
                "采用标签": snapshot_rows,
            }
            lineage.record_acceptance_event(
                snapshot,
                model_id=entry_id,
                model_version=str(model.get("模型版本", "")),
                adopted_count=len(snapshot_rows),
            )
        return store.find(self.MODULE, entry_id), (
            f"模型验收完成，采用 {len(snapshot_rows)} 个生效标签；"
            "已作废/已归档标签未纳入，快照已固化"
        )

    @staticmethod
    def _freeze_label(label: dict[str, Any]) -> dict[str, Any]:
        """验收采用标签的不可变副本：明确它和哪个评估一起被实际使用。"""
        basis = label.get("原标签依据") or {}
        return {
            "标签id": label["id"],
            "sample_id": label.get("sample_id"),
            "样本编号": label.get("样本编号"),
            "条款原文": label.get("条款原文"),
            "标签值": label.get("标签值"),
            "来源": label.get("来源"),
            "生效时间": label.get("生效时间"),
            "原标签依据": basis,
            "关联评估id": basis.get("评估id"),
            "关联评估编号": basis.get("评估编号"),
            "原始等级": basis.get("原始等级"),
        }

    def acceptance(self, entry_id: int) -> dict[str, Any] | None:
        """读取历史验收的固化快照；不存在或未验收返回 None。"""
        entry = self.get_entry(entry_id)
        if entry is None:
            return None
        return {
            "模型id": entry_id,
            "模型版本": entry.get("模型版本"),
            "验收时间": entry.get("验收时间"),
            "验收快照": entry.get("验收快照"),
        }

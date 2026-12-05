"""纠错反馈领域服务。

「纠错确认」是一条跨模块办理路径，在单个事务里完成：

1. 沿已采用标签的沿革核对当前生效标签与它实际配套使用的原始评估；
2. 旧生效标签作废、新纠正标签生效（同一段原文方向相反的两份纠错各留一次
   实际生效变更，沿革事件流里两次都能查到）；
3. 从确认后的纠错反馈追到引用过该片段的历史验收（按条款原文匹配快照）；
4. 针对同一片段登记复验，固化原始等级与原始评估定位，形成当前待复验范围。
"""
from __future__ import annotations

from typing import Any

from app.services import lineage
from app.services.base import BaseModuleService
from app.store import store


class FeedbackService(BaseModuleService):
    MODULE = "feedback"
    ENTITY = "纠错"
    OPERATION_TERM = "纠错确认"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "纠错编号",
        "原预测项",
        "正确结果",
        "纠正原因",
        "关联样本",
        "条款原文",
        "负责人",
        "附注",
    ]
    REQUIRED_FIELDS = ["纠错编号", "原预测项", "正确结果", "关联样本"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"纠错确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def after_create(self, entry, values=None):
        entry["确认链路"] = None

    def _run_action(self, entry_id, action, values=None, remark=None):
        if action != "纠错确认":
            return super()._run_action(entry_id, action, values, remark)
        with store.bulk_edit(
            [
                self.MODULE,
                "train_data",
                "risk_model",
                lineage.SAMPLE_LABEL,
                lineage.LABEL_EVENT,
                lineage.REVALIDATION,
                "risk_result",
            ]
        ) as snapshot:
            feedback = next(
                (row for row in snapshot[self.MODULE] if row["id"] == entry_id), None
            )
            if feedback is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            sample = self._resolve_sample(feedback, snapshot["train_data"])
            if sample is None:
                return None, (
                    f"关联样本 {feedback.get('关联样本')} 不存在；"
                    "请在「关联样本」填写训练样本 id"
                )
            old_label = lineage.active_label_for_sample(snapshot, sample["id"])
            if old_label is None:
                return None, "该片段尚无生效标签，无法纠错；请先确认训练样本"
            new_label_value = str(feedback.get("正确结果") or "").strip()
            label, message = lineage.apply_correction(
                snapshot,
                sample=sample,
                new_label=new_label_value,
                source="纠错反馈",
                feedback_id=entry_id,
                reason=str(feedback.get("纠正原因") or remark or ""),
            )
            if label is None:
                return None, message
            # 从纠错反馈追到引用过同一片段的历史验收（验收快照按原文匹配）。
            acceptance_hits = self._trace_acceptances(sample, snapshot["risk_model"])
            basis = old_label.get("原标签依据") or {}
            assessment = self._assessment_locator(basis, snapshot["risk_result"])
            revalidation = lineage.register_revalidation(
                snapshot,
                sample=sample,
                original_grade=str(basis.get("原始等级") or old_label.get("标签值") or ""),
                current_label=new_label_value,
                feedback_id=entry_id,
                acceptance_ids=[hit["模型id"] for hit in acceptance_hits],
                assessment=assessment,
                owner=str(feedback.get("负责人") or ""),
            )
            feedback["status"] = "已确认"
            feedback["pending"] = False
            feedback["abnormal"] = False
            feedback["确认链路"] = {
                "旧标签id": old_label["id"],
                "新标签id": label["id"],
                "原标签值": old_label.get("标签值"),
                "新标签值": new_label_value,
                "原标签依据": basis,
                "命中历史验收": acceptance_hits,
                "复验id": revalidation["id"],
                "复验编号": revalidation["复验编号"],
                "原始评估定位": assessment,
            }
            feedback["条款原文"] = sample.get("条款原文", "")
        return store.find(self.MODULE, entry_id), (
            f"{message}；已登记复验 {revalidation['复验编号']}，"
            f"待复验范围含历史验收 {[hit['模型id'] for hit in acceptance_hits] or '无'}"
        )

    @staticmethod
    def _resolve_sample(
        feedback: dict[str, Any], samples: list[dict[str, Any]]
    ) -> dict[str, Any] | None:
        raw = feedback.get("关联样本")
        try:
            sample_id = int(raw)
        except (TypeError, ValueError):
            return None
        return next((row for row in samples if row["id"] == sample_id), None)

    @staticmethod
    def _trace_acceptances(
        sample: dict[str, Any], models: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """核对哪个标签和哪个评估一起被实际使用：扫描历史验收快照里的原文。"""
        text = sample.get("条款原文", "")
        hits: list[dict[str, Any]] = []
        for model in models:
            snapshot_data = model.get("验收快照")
            if not snapshot_data:
                continue
            for adopted in snapshot_data.get("采用标签", []):
                if adopted.get("条款原文") == text:
                    hits.append(
                        {
                            "模型id": model["id"],
                            "模型版本": model.get("模型版本"),
                            "验收编号": snapshot_data.get("验收编号"),
                            "验收时间": snapshot_data.get("验收时间"),
                            "采用标签id": adopted.get("标签id"),
                            "采用标签值": adopted.get("标签值"),
                            "配套评估id": adopted.get("关联评估id"),
                            "配套评估编号": adopted.get("关联评估编号"),
                            "原始等级": adopted.get("原始等级"),
                        }
                    )
                    break
        return hits

    @staticmethod
    def _assessment_locator(
        basis: dict[str, Any], risk_rows: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """逐项定位原始等级：优先沿用标签固化的依据，再回查风险评估表补齐。"""
        assessment_id = basis.get("评估id")
        matched = next(
            (row for row in risk_rows if assessment_id and row["id"] == assessment_id),
            None,
        )
        if matched is None and basis.get("评估编号"):
            matched = next(
                (
                    row
                    for row in risk_rows
                    if row.get("评估编号") == basis.get("评估编号")
                ),
                None,
            )
        if matched is None:
            return dict(basis)
        return {
            "依据类型": basis.get("依据类型", "风险评估"),
            "评估id": matched["id"],
            "评估编号": matched.get("评估编号"),
            "条款编号": matched.get("条款编号"),
            "原始等级": matched.get("风险等级"),
            "置信度值": matched.get("置信度值"),
        }

    def trace(self, entry_id: int) -> dict[str, Any] | None:
        """确认后的纠错反馈 → 旧标签/原依据/历史验收/复验的完整追溯视图。"""
        feedback = self.get_entry(entry_id)
        if feedback is None:
            return None
        chain = feedback.get("确认链路") or {}
        sample_id = None
        try:
            sample_id = int(feedback.get("关联样本"))
        except (TypeError, ValueError):
            sample_id = None
        lineage_view = lineage.lineage_overview(sample_id) if sample_id else {}
        return {
            "纠错id": entry_id,
            "纠错编号": feedback.get("纠错编号"),
            "状态": feedback.get("status"),
            "关联样本": sample_id,
            "条款原文": feedback.get("条款原文"),
            "确认链路": chain,
            "标签沿革": lineage_view.get("标签链", []),
            "沿革事件": lineage_view.get("沿革事件", []),
            "复验登记": lineage_view.get("复验登记", []),
        }

"""标注沿革相关模块的只读台账服务。

这四个模块只由 :mod:`app.services.lineage` 在跨模块事务里写入，
通用资源动作不能直接改写，因此这里只暴露列表/详情查询能力。
"""
from __future__ import annotations

from app.services import lineage
from app.services.base import BaseModuleService


class _ReadonlyLedgerService(BaseModuleService):
    ACTION_RULES: dict[str, str] = {}

    def run_action(self, entry_id, action, values=None, remark=None):
        return None, f"{self.ENTITY}为系统台账，只能通过标注办理路径变更，不支持动作「{action}」"


class SampleLabelService(_ReadonlyLedgerService):
    MODULE = lineage.SAMPLE_LABEL
    ENTITY = "生效标签"
    LIST_FIELDS = [
        "样本编号",
        "条款原文",
        "标签值",
        "标签状态",
        "来源",
        "生效时间",
        "作废时间",
        "归档时间",
        "归档批次",
        "纠错编号",
    ]
    REQUIRED_FIELDS: list[str] = []
    STATUS_ORDER = [lineage.LABEL_ACTIVE, lineage.LABEL_VOIDED, lineage.LABEL_ARCHIVED]


class LabelEventService(_ReadonlyLedgerService):
    MODULE = lineage.LABEL_EVENT
    ENTITY = "标注沿革事件"
    LIST_FIELDS = [
        "时间",
        "事件类型",
        "样本编号",
        "原标签值",
        "新标签值",
        "来源",
        "关联纠错",
        "关联归档批次",
        "关联评估",
        "关联验收",
        "备注",
    ]
    REQUIRED_FIELDS: list[str] = []
    STATUS_ORDER = ["已确认"]


class LabelArchiveService(_ReadonlyLedgerService):
    MODULE = lineage.LABEL_ARCHIVE
    ENTITY = "归档批次"
    LIST_FIELDS = [
        "归档编号",
        "样本编号",
        "标签状态",
        "目标标签",
        "已处理标签",
        "待处理标签",
        "发起时间",
        "中断时间",
        "完成时间",
        "失败原因",
    ]
    REQUIRED_FIELDS: list[str] = []
    STATUS_ORDER = [
        lineage.ARCHIVE_RUNNING,
        lineage.ARCHIVE_INTERRUPTED,
        lineage.ARCHIVE_DONE,
        "已恢复",
    ]


class RevalidationService(_ReadonlyLedgerService):
    MODULE = lineage.REVALIDATION
    ENTITY = "复验登记"
    LIST_FIELDS = [
        "复验编号",
        "样本编号",
        "条款原文",
        "原始等级",
        "当前标签",
        "关联纠错",
        "关联验收",
        "原始评估定位",
        "负责人",
    ]
    REQUIRED_FIELDS: list[str] = []
    STATUS_ORDER = ["待复验", "已复验"]
    # 复验登记由纠错确认自动产生，只允许把待复验项办结，不允许手工新建/改写内容。
    ACTION_RULES = {"复验办结": "已复验"}

    def run_action(self, entry_id, action, values=None, remark=None):
        if action != "复验办结":
            return super().run_action(entry_id, action, values, remark)
        from app.store import store

        with store.edit(self.MODULE):
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在"
            if entry.get("status") == "已复验":
                return None, "该复验已办结，无需重复操作"
            entry["status"] = "已复验"
            entry["pending"] = False
            return entry, "复验已办结，待复验范围相应收缩"

    def pending_scope(self) -> list[dict]:
        """当前待复验范围：纠错确认后逐片段累计，复验完成前一直保留。"""
        return [row for row in self._ledger_rows() if row.get("status") == "待复验"]

    def _ledger_rows(self):
        from app.store import store

        return store.rows(self.MODULE)

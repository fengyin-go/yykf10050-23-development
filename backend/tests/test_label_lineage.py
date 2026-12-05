# 标注沿革、可恢复归档与复验办理路径的端到端场景测试。
# 每个用例使用独立临时库，避免互相污染；按业务剧本而非函数组织。
from __future__ import annotations

import importlib
import os

import pytest


@pytest.fixture()
def app_ctx(tmp_path, monkeypatch):
    db_path = tmp_path / "scenario.sqlite3"
    monkeypatch.setenv("WORKBENCH_DB", str(db_path))
    # store 在导入时即按环境变量定位数据库，需重新装载整条服务链。
    import app.store as store_mod
    importlib.reload(store_mod)
    import app.services.base as base_mod
    importlib.reload(base_mod)
    import app.services.lineage as lineage_mod
    importlib.reload(lineage_mod)
    for name in (
        "ledgers",
        "train_data",
        "risk_model",
        "feedback",
        "clause",
    ):
        module = importlib.import_module(f"app.services.{name}")
        importlib.reload(module)
    import app.services as services_mod
    importlib.reload(services_mod)
    lineage_mod.set_archive_fault(None)
    yield services_mod, lineage_mod, store_mod
    lineage_mod.set_archive_fault(None)


def _make_sample(services, text, label, code="TRAI-S1"):
    svc = services.SERVICES["train_data"]
    entry, missing = svc.create_entry(
        {
            "样本编号": code,
            "条款原文": text,
            "标注结果": label,
            "标注人员": "法务甲",
            "负责人": "法务甲",
            "附注": "",
        }
    )
    assert not missing
    return entry


def _confirm_sample(services, sample_id):
    svc = services.SERVICES["train_data"]
    entry, message = svc.run_action(sample_id, "样本确认")
    assert entry is not None, message
    return entry


def _feedback(services, sample_id, wrong, right, reason, code):
    svc = services.SERVICES["feedback"]
    entry, missing = svc.create_entry(
        {
            "纠错编号": code,
            "原预测项": wrong,
            "正确结果": right,
            "纠正原因": reason,
            "关联样本": sample_id,
            "负责人": "法务乙",
            "附注": "",
        }
    )
    assert not missing
    confirmed, message = svc.run_action(entry["id"], "纠错确认")
    assert confirmed is not None, message
    return confirmed


class TestLabelLineageLifecycle:
    def test_adopt_then_correct_keeps_persistent_lineage(self, app_ctx):
        services, lineage, _ = app_ctx
        text = "甲方单方终止合同且承担连带赔偿责任，违约金无上限。"
        sample = _make_sample(services, text, "高")
        _confirm_sample(services, sample["id"])

        labels = services.SERVICES["sample_label"]
        active = lineage.active_labels()
        assert len(active) == 1
        assert active[0]["标签值"] == "高"
        assert active[0]["标签状态"] == lineage.LABEL_ACTIVE

        # 人工纠正：高 -> 中，旧标签作废但保留原标签依据。
        confirmed = _feedback(services, sample["id"], "高", "中", "人工复核应为中", "FEED-S1")
        chain = confirmed["确认链路"]
        assert chain["原标签值"] == "高"
        assert chain["新标签值"] == "中"

        labels_rows = labels.list_entries(page=1, size=50)[0]
        by_state = {row["标签状态"]: row for row in labels_rows}
        assert set(by_state) == {lineage.LABEL_ACTIVE, lineage.LABEL_VOIDED}
        assert by_state[lineage.LABEL_ACTIVE]["标签值"] == "中"
        assert by_state[lineage.LABEL_VOIDED]["标签值"] == "高"
        # 原标签依据随标签链持久保留，作废后仍能定位。
        assert by_state[lineage.LABEL_VOIDED]["原标签依据"]["依据类型"]

        events = services.SERVICES["label_event"].list_entries(page=1, size=50)[0]
        kinds = [event["事件类型"] for event in events]
        assert "标签登记" in kinds and "标签纠正" in kinds and "复验登记" in kinds

    def test_opposite_corrections_both_recorded(self, app_ctx):
        services, lineage, _ = app_ctx
        text = "双方可协商变更履行期限并另行约定补充条款。"
        sample = _make_sample(services, text, "高", code="TRAI-OP")
        _confirm_sample(services, sample["id"])
        _feedback(services, sample["id"], "高", "中", "第一次纠错", "FEED-OP1")
        # 同一段原文方向相反的第二份已签纠错：中 -> 高。
        confirmed = _feedback(services, sample["id"], "中", "高", "方向相反的再纠错", "FEED-OP2")
        assert confirmed["确认链路"]["原标签值"] == "中"
        assert confirmed["确认链路"]["新标签值"] == "高"

        view = services.SERVICES["train_data"].lineage(sample["id"])
        corrections = [e for e in view["沿革事件"] if e["事件类型"] == "标签纠正"]
        assert [(e["原标签值"], e["新标签值"]) for e in corrections] == [
            ("高", "中"),
            ("中", "高"),
        ]
        # 两次实际生效变更都在；当前只剩一个生效标签。
        assert lineage.active_labels()[0]["标签值"] == "高"
        chain = view["标签链"]
        assert [row["标签状态"] for row in chain].count(lineage.LABEL_VOIDED) == 2

    def test_same_value_correction_rejected(self, app_ctx):
        services, _, _ = app_ctx
        sample = _make_sample(services, "通知送达条款。", "低", code="TRAI-DUP")
        _confirm_sample(services, sample["id"])
        svc = services.SERVICES["feedback"]
        entry, _ = svc.create_entry(
            {
                "纠错编号": "FEED-DUP",
                "原预测项": "低",
                "正确结果": "低",
                "纠正原因": "无变化",
                "关联样本": sample["id"],
                "负责人": "法务乙",
            }
        )
        result, message = svc.run_action(entry["id"], "纠错确认")
        assert result is None
        assert "一致" in message

    def test_explicit_assessment_basis_is_frozen_on_label(self, app_ctx):
        services, _, _ = app_ctx
        # 先登记一条原始风险评估，再让样本显式关联它，验证标签与该评估一起被使用。
        assessment, missing = services.SERVICES["risk_result"].create_entry(
            {
                "评估编号": "RISK-LINK-1",
                "条款编号": "CLAU-LINK-1",
                "风险等级": "高",
                "置信度值": "0.82",
                "负责人": "算法员",
            }
        )
        assert not missing
        sample, missing = services.SERVICES["train_data"].create_entry(
            {
                "样本编号": "TRAI-LINK",
                "条款原文": "对应 CLAU-LINK-1 的条款原文。",
                "标注结果": "高",
                "关联评估": "RISK-LINK-1",
                "标注人员": "法务甲",
                "负责人": "法务甲",
            }
        )
        assert not missing
        confirmed, _ = services.SERVICES["train_data"].run_action(sample["id"], "样本确认")
        label = services.SERVICES["sample_label"].list_entries(page=1, size=10)[0][0]
        basis = label["原标签依据"]
        assert basis["依据类型"] == "风险评估"
        assert basis["评估id"] == assessment["id"]
        assert basis["评估编号"] == "RISK-LINK-1"
        assert basis["原始等级"] == "高"
        assert confirmed["原标签依据"]["评估编号"] == "RISK-LINK-1"


class TestArchivalAndRecovery:
    def test_archive_interrupt_retry_and_restore(self, app_ctx):
        services, lineage, store_mod = app_ctx
        text = "甲方不可撤销地承担无条件赔偿与连带责任。"
        sample = _make_sample(services, text, "高", code="TRAI-ARC")
        _confirm_sample(services, sample["id"])
        _feedback(services, sample["id"], "高", "中", "第一次改判", "FEED-ARC1")
        _feedback(services, sample["id"], "中", "低", "第二次改判", "FEED-ARC2")

        # 两个已作废标签（高、中）+ 一个生效标签（低）；生效标签不在归档范围。
        voided = [
            row
            for row in store_mod.store.rows(lineage.SAMPLE_LABEL)
            if row["标签状态"] == lineage.LABEL_VOIDED
        ]
        assert len(voided) == 2
        # 注入第一步后故障，验证断点持久化且第二个作废标签仍挂在待处理上。
        lineage.set_archive_fault(1)
        sample_row, message = services.SERVICES["train_data"].run_action(
            sample["id"], "归档标签"
        )
        assert "中断" in message
        assert sample_row["status"] == "归档中"
        batch_id = sample_row["关联归档批次"]

        # 模拟重新进入工作台：重新从仓库读取，中断状态仍在，已处理标签不回滚。
        batch = store_mod.store.find(lineage.LABEL_ARCHIVE, batch_id)
        assert batch["标签状态"] == lineage.ARCHIVE_INTERRUPTED
        assert len(batch["已处理标签"]) == 1
        assert len(batch["待处理标签"]) == 1
        states = {row["标签状态"] for row in store_mod.store.rows(lineage.SAMPLE_LABEL)}
        assert states == {
            lineage.LABEL_ARCHIVED,
            lineage.LABEL_VOIDED,
            lineage.LABEL_ACTIVE,
        }

        # 重试续跑（不再注入故障）。
        lineage.set_archive_fault(None)
        sample_row, message = services.SERVICES["train_data"].run_action(
            sample["id"], "归档重试"
        )
        assert message == "归档重试完成"
        assert sample_row["status"] == "已归档"
        batch = store_mod.store.find(lineage.LABEL_ARCHIVE, batch_id)
        assert batch["标签状态"] == lineage.ARCHIVE_DONE
        assert not batch["待处理标签"]

        # 两个作废标签都已归档且仍能定位原始评估依据；生效标签始终保持活跃。
        archived = [
            row
            for row in store_mod.store.rows(lineage.SAMPLE_LABEL)
            if row["标签状态"] == lineage.LABEL_ARCHIVED
        ]
        assert {row["标签值"] for row in archived} == {"高", "中"}
        assert all(row["原标签依据"] for row in archived)
        active = [
            row
            for row in store_mod.store.rows(lineage.SAMPLE_LABEL)
            if row["标签状态"] == lineage.LABEL_ACTIVE
        ]
        assert [row["标签值"] for row in active] == ["低"]
        view = services.SERVICES["train_data"].lineage(sample["id"])
        assert any(e["事件类型"] == "标签归档" for e in view["沿革事件"])

        # 恢复：作废标签回到归档前状态，生效标签不受影响，沿革依旧可查。
        sample_row, message = services.SERVICES["train_data"].run_action(
            sample["id"], "恢复标签"
        )
        assert "恢复" in message
        states = {row["标签状态"] for row in store_mod.store.rows(lineage.SAMPLE_LABEL)}
        assert lineage.LABEL_ARCHIVED not in states
        assert lineage.LABEL_ACTIVE in states and lineage.LABEL_VOIDED in states

    def test_archive_without_voided_label_rejected(self, app_ctx):
        services, _, _ = app_ctx
        sample = _make_sample(services, "仅生效标签片段。", "中", code="TRAI-NOVOID")
        _confirm_sample(services, sample["id"])
        result, message = services.SERVICES["train_data"].run_action(
            sample["id"], "归档标签"
        )
        assert result is None
        assert "已作废" in message

    def test_retry_picks_up_opposite_correction_confirmed_during_gap(self, app_ctx):
        services, lineage, store_mod = app_ctx
        text = "延期履行需双方协商并补充约定。"
        sample = _make_sample(services, text, "高", code="TRAI-GAP")
        _confirm_sample(services, sample["id"])
        first = _feedback(services, sample["id"], "高", "中", "第一次", "FEED-GAP1")
        first_label_id = first["确认链路"]["新标签id"]

        # 归档在处理完旧作废标签（高）后中断，中标签此时为生效标签不在首批范围。
        lineage.set_archive_fault(1)
        sample_row, message = services.SERVICES["train_data"].run_action(sample["id"], "归档标签")
        assert "中断" in message
        batch_id = sample_row["关联归档批次"]
        # 首批批次只有一个作废标签，故障发生在它提交后、批次完成前。
        assert store_mod.store.find(lineage.LABEL_ARCHIVE, batch_id)["待处理标签"] == []
        assert (
            store_mod.store.find(lineage.LABEL_ARCHIVE, batch_id)["标签状态"]
            == lineage.ARCHIVE_INTERRUPTED
        )

        # 中断窗口内确认方向相反的新纠错：中作废、高重新生效，产生第二个作废标签。
        second = _feedback(services, sample["id"], "中", "高", "重试前的相反纠错", "FEED-GAP2")
        assert second["确认链路"]["新标签id"] != first_label_id

        lineage.set_archive_fault(None)
        batch, message = lineage.retry_archive(batch_id)
        assert message == "归档重试完成"
        # 首批批次续跑完成；第二次纠错产生的作废中标签需另行归档。
        assert batch["标签状态"] == lineage.ARCHIVE_DONE
        # 沿革记录两次实际生效的纠正，且当前待复验范围有两条登记。
        events = store_mod.store.rows(lineage.LABEL_EVENT)
        corrections = [e for e in events if e["事件类型"] == "标签纠正"]
        assert len(corrections) == 2
        pending = services.SERVICES["revalidation"].pending_scope()
        assert len(pending) == 2
        assert {row["关联纠错"] for row in pending} == {
            first["id"],
            second["id"],
        }
        # 再发起一次归档，把重试窗口内新增的作废中标签也归档。
        _, message = services.SERVICES["train_data"].run_action(sample["id"], "归档标签")
        assert message == "归档完成"
        archived_values = {
            row["标签值"]
            for row in store_mod.store.rows(lineage.SAMPLE_LABEL)
            if row["标签状态"] == lineage.LABEL_ARCHIVED
        }
        assert archived_values == {"高", "中"}
        assert lineage.active_labels()[0]["标签值"] == "高"


class TestModelAcceptance:
    def test_acceptance_snapshot_immutable_after_archival(self, app_ctx):
        services, lineage, store_mod = app_ctx
        text = "单方终止并触发全额赔偿条款。"
        sample = _make_sample(services, text, "高", code="TRAI-A")
        _confirm_sample(services, sample["id"])

        # 型号 A 验收采用「高」。
        model_a, missing = services.SERVICES["risk_model"].create_entry(
            {"模型版本": "型号A", "训练样本": "TRAI-A", "准确率值": "0.91", "负责人": "算法员"}
        )
        assert not missing
        model_a, message = services.SERVICES["risk_model"].run_action(
            model_a["id"], "模型确认"
        )
        assert model_a is not None
        snap_a = model_a["验收快照"]
        assert snap_a["采用标签数"] == 1
        assert snap_a["采用标签"][0]["标签值"] == "高"

        # 改成人工标中并归档高标签。
        _feedback(services, sample["id"], "高", "中", "人工改判", "FEED-A")
        services.SERVICES["train_data"].run_action(sample["id"], "归档标签")

        # 旧验收仍指向已归档的高：快照内容不随后续变更而变化。
        view_a = services.SERVICES["risk_model"].acceptance(model_a["id"])
        assert view_a["验收快照"]["采用标签"][0]["标签值"] == "高"
        assert view_a["验收快照"] == snap_a
        adopted_id = snap_a["采用标签"][0]["标签id"]
        stored = next(
            row for row in store_mod.store.rows(lineage.SAMPLE_LABEL) if row["id"] == adopted_id
        )
        assert stored["标签状态"] == lineage.LABEL_ARCHIVED
        # 人工纠正后的中标签保持生效，新验收仍可采用，但不会再用到已归档的高。
        active = lineage.active_labels()
        assert [row["标签值"] for row in active] == ["中"]

    def test_new_acceptance_excludes_voided_and_archived_labels(self, app_ctx):
        services, lineage, _ = app_ctx
        text_a = "连带责任与不可撤销担保。"
        sample_a = _make_sample(services, text_a, "高", code="TRAI-B1")
        _confirm_sample(services, sample_a["id"])
        text_b = "备案登记后通知送达。"
        sample_b = _make_sample(services, text_b, "低", code="TRAI-B2")
        _confirm_sample(services, sample_b["id"])

        # 型号 A 先验收，锁定两个生效标签。
        model_a, _ = services.SERVICES["risk_model"].create_entry(
            {"模型版本": "型号A", "训练样本": "B1,B2", "准确率值": "0.88", "负责人": "算法员"}
        )
        services.SERVICES["risk_model"].run_action(model_a["id"], "模型确认")

        # 型号 B 验收同时，样本 A 的标签被纠正并归档。
        _feedback(services, sample_a["id"], "高", "中", "并行纠正", "FEED-B")
        _, archive_message = services.SERVICES["train_data"].run_action(
            sample_a["id"], "归档标签"
        )
        assert "完成" in archive_message

        model_b, _ = services.SERVICES["risk_model"].create_entry(
            {"模型版本": "型号B", "训练样本": "B1,B2", "准确率值": "0.93", "负责人": "算法员"}
        )
        model_b, message = services.SERVICES["risk_model"].run_action(
            model_b["id"], "模型确认"
        )
        adopted = model_b["验收快照"]["采用标签"]
        # 已作废后又归档的高标签绝不进入新验收；样本 A 只剩纠正后的生效中标签。
        sample_ids = {row["sample_id"] for row in adopted}
        assert sample_ids == {sample_a["id"], sample_b["id"]}
        assert all(
            row["sample_id"] != sample_a["id"] or row["标签值"] == "中"
            for row in adopted
        )
        assert lineage.LABEL_VOIDED in model_b["验收快照"]["排除标签状态"]
        assert lineage.LABEL_ARCHIVED in model_b["验收快照"]["排除标签状态"]

    def test_acceptance_without_active_label_rejected(self, app_ctx):
        services, _, _ = app_ctx
        sample = _make_sample(services, "无标签片段。", "中", code="TRAI-NONE")
        # 不执行样本确认，因此没有任何生效标签。
        model, _ = services.SERVICES["risk_model"].create_entry(
            {"模型版本": "型号X", "训练样本": "TRAI-NONE", "准确率值": "0.7", "负责人": "算法员"}
        )
        result, message = services.SERVICES["risk_model"].run_action(
            model["id"], "模型确认"
        )
        assert result is None
        assert "生效标签" in message


class TestFeedbackTraceAndRevalidation:
    def test_trace_feedback_to_old_acceptance_and_revalidation(self, app_ctx):
        services, lineage, _ = app_ctx
        text = "赔偿计算方式为合同金额的百分之二十。"
        sample = _make_sample(services, text, "高", code="TRAI-T")
        _confirm_sample(services, sample["id"])

        model, _ = services.SERVICES["risk_model"].create_entry(
            {"模型版本": "型号A", "训练样本": "TRAI-T", "准确率值": "0.9", "负责人": "算法员"}
        )
        services.SERVICES["risk_model"].run_action(model["id"], "模型确认")

        feedback = _feedback(services, sample["id"], "高", "中", "改判中", "FEED-T")
        trace = services.SERVICES["feedback"].trace(feedback["id"])

        # 从确认后的纠错反馈追到旧验收，并明确标签与哪个评估一起被使用。
        hits = trace["确认链路"]["命中历史验收"]
        assert len(hits) == 1
        assert hits[0]["模型id"] == model["id"]
        assert hits[0]["采用标签值"] == "高"

        # 针对同一片段的复验已登记，可逐项定位原始等级。
        pending = services.SERVICES["revalidation"].pending_scope()
        assert len(pending) == 1
        rev = pending[0]
        assert rev["关联样本"] == sample["id"]
        assert rev["原始等级"]
        assert rev["当前标签"] == "中"
        assert model["id"] in rev["关联验收"]
        assert rev["原始评估定位"]

        # 追溯视图同时带完整标签沿革。
        assert [row["标签值"] for row in trace["标签沿革"] if row["标签状态"] == lineage.LABEL_VOIDED] == ["高"]

    def test_revalidation_can_be_completed_and_leaves_scope(self, app_ctx):
        services, lineage, _ = app_ctx
        sample = _make_sample(services, "保密条款附连带责任。", "高", code="TRAI-REV")
        _confirm_sample(services, sample["id"])
        feedback = _feedback(services, sample["id"], "高", "中", "改判", "FEED-REV")
        revalidation_service = services.SERVICES["revalidation"]
        pending = revalidation_service.pending_scope()
        assert len(pending) == 1
        rev_id = pending[0]["id"]

        done, message = revalidation_service.run_action(rev_id, "复验办结")
        assert done is not None and "办结" in message
        assert revalidation_service.pending_scope() == []
        # 办结后复验记录仍在台账里，可逐项回看原始等级，只是离开待复验范围。
        record = revalidation_service.get_entry(rev_id)
        assert record["status"] == "已复验"
        assert record["原始等级"] == "高"
        assert record["关联纠错"] == feedback["id"]

    def test_feedback_requires_known_sample(self, app_ctx):
        services, _, _ = app_ctx
        svc = services.SERVICES["feedback"]
        entry, _ = svc.create_entry(
            {
                "纠错编号": "FEED-X",
                "原预测项": "高",
                "正确结果": "低",
                "纠正原因": "样本不存在",
                "关联样本": 9999,
                "负责人": "法务乙",
            }
        )
        result, message = svc.run_action(entry["id"], "纠错确认")
        assert result is None
        assert "关联样本" in message

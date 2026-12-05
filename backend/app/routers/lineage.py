"""标注沿革办理路径接口。

资源路由负责通用增删查改，本路由只暴露标签沿革领域的只读追溯视图与
可恢复归档入口，路由层不做业务判断，全部委托给领域服务。
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException

from app.services import service_for
from app.services import lineage

router = APIRouter(prefix="/api/lineage", tags=["标注沿革"])


@router.get("/samples/{sample_id}")
def sample_lineage(sample_id: int) -> dict:
    """单个训练样本的办理路径：标签链、沿革事件、归档批次、复验登记。"""
    train_service = service_for("train_data")
    if train_service.get_entry(sample_id) is None:
        raise HTTPException(status_code=404, detail=f"训练样本 {sample_id} 不存在")
    return train_service.lineage(sample_id)


@router.get("/labels/active")
def active_labels() -> dict:
    """当前生效标签清单：明确新模型验收允许纳入的样本范围。"""
    rows = lineage.active_labels()
    return {"total": len(rows), "items": rows}


@router.get("/feedback/{feedback_id}")
def feedback_trace(feedback_id: int) -> dict:
    """从确认后的纠错反馈追到旧标签、原标签依据、历史验收与复验登记。"""
    feedback_service = service_for("feedback")
    view = feedback_service.trace(feedback_id)
    if view is None:
        raise HTTPException(status_code=404, detail=f"纠错 {feedback_id} 不存在")
    return view


@router.get("/models/{model_id}/acceptance")
def model_acceptance(model_id: int) -> dict:
    """历史验收固化快照：刷新或重新进入工作台后仍与采用时的资料一致。"""
    model_service = service_for("risk_model")
    view = model_service.acceptance(model_id)
    if view is None:
        raise HTTPException(status_code=404, detail=f"风险模型 {model_id} 不存在")
    if view["验收快照"] is None:
        raise HTTPException(status_code=409, detail=f"风险模型 {model_id} 尚未验收，无固化快照")
    return view


@router.get("/revalidation/pending")
def pending_revalidation() -> dict:
    """当前待复验范围：按片段列出原始等级、当前标签与命中的历史验收。"""
    revalidation_service = service_for("revalidation")
    rows = revalidation_service.pending_scope()
    return {"total": len(rows), "items": rows}


@router.post("/archives/{batch_id}/retry")
def retry_archive(batch_id: int) -> dict:
    """归档中断后按断点续跑。"""
    batch, message = lineage.retry_archive(batch_id)
    if batch is None:
        raise HTTPException(status_code=404, detail=message)
    return {"ok": True, "message": message, "batch": batch}

"""业务路由汇总：标注办理路径先注册，通用模块资源路由兜底动态路径。"""
from __future__ import annotations

from app.routers import lineage, resource

ROUTERS = [lineage, resource]

"""数据标记领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。"""
from __future__ import annotations

from app.services.base import BaseModuleService


class QualityFlagService(BaseModuleService):
    MODULE = "quality_flag"
    ENTITY = "质量标记"
    OPERATION_TERM = "添加标记"
    ACTION_HOLD = None
    LIST_FIELDS = ["原始读数编号", "标记类型", "标记理由", "标记人", "检定编号", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["原始读数编号", "标记类型", "标记理由"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"添加标记": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

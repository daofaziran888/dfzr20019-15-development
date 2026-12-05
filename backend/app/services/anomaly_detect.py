"""异常检测领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。"""
from __future__ import annotations

from datetime import datetime

from app.services.base import BaseModuleService


class AnomalyDetectService(BaseModuleService):
    MODULE = "anomaly_detect"
    ENTITY = "异常事件"
    OPERATION_TERM = "标记异常"
    ACTION_HOLD = None
    LIST_FIELDS = ["批次编号", "异常类型", "偏离阈值", "发生时段", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["批次编号", "异常类型", "偏离阈值"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"标记异常": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _run_action(self, entry_id, action):
        entry, message = super()._run_action(entry_id, action)
        if entry is not None:
            todo = entry.get("更正待办")
            if todo and todo.get("状态") == "待办理":
                todo["状态"] = "已办理"
                todo["办理动作"] = action
                todo["办理时间"] = datetime.now().isoformat(timespec="seconds")
        return entry, message

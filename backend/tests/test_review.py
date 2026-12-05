"""按检定批量复核的契约：逐项签认、误报处置消费、更正待办与整包重试。"""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from app.review_feature import (
    DecisionItem,
    ReviewBatchPayload,
    apply_batch,
    create_batch,
    get_batch,
    list_batches,
    retry_batch,
)
from app.services import service_for
from app.store import store


class ReviewTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.addCleanup(store.__init__)  # 测试结束后把单例库指回默认路径
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "WORKBENCH_DB": str(Path(temp) / "workbench.sqlite3"),
                    "REVIEW_DB": str(Path(temp) / "review.sqlite3"),
                },
            )
        )
        store.__init__()  # 指向隔离库并写入示例数据
        self.flags = service_for("quality_flag")
        self.anomalies = service_for("anomaly_detect")

    def make_flag(self, reading, calibration="CALI-0001", action="添加标记"):
        entry, missing = self.flags.create_entry(
            {
                "原始读数编号": reading,
                "标记类型": "仪器离群",
                "标记理由": "检定超差",
                "检定编号": calibration,
                "负责人": "检修员甲",
            }
        )
        self.assertEqual(missing, [])
        if action:
            entry, _ = self.flags.run_action(entry["id"], action)
        return entry

    def make_anomaly(self, batch="AGG-T1", action=None):
        entry, missing = self.anomalies.create_entry(
            {"批次编号": batch, "异常类型": "位移突增", "偏离阈值": "1.5", "负责人": "值守员乙"}
        )
        self.assertEqual(missing, [])
        if action:
            entry, _ = self.anomalies.run_action(entry["id"], action)
        return entry

    def review(self, calibration, decisions, reviewer="检修员甲"):
        return create_batch(
            ReviewBatchPayload(
                calibration=calibration, reviewer=reviewer, decisions=decisions
            )
        )

    def test_restore_decision_scoped_and_consumed(self):
        # Q33 可恢复并在包内；同读数的包外拒收意见与等现场复核的 Q34 都不受影响
        q33 = self.make_flag("RAW-Q33")
        sibling = self.make_flag("RAW-Q33")
        q34 = self.make_flag("RAW-Q34")
        anomaly = self.make_anomaly(action="提交确认")
        batch = self.review(
            "CALI-0001",
            [DecisionItem(flag_id=q33["id"], decision="恢复可用", anomaly_id=anomaly["id"])],
        )
        self.assertEqual(batch["items"][0]["state"], "已签认")
        self.assertEqual(batch["summary"], {"已签认": 1, "待重试": 0, "处置已办结": 0, "处置待办理": 1})
        receipt = batch["receipt"]

        restored = self.flags.get_entry(q33["id"])
        self.assertEqual(restored["status"], "已撤回")
        self.assertEqual(restored["复核决定"], "恢复可用")
        self.assertEqual(restored["复核人"], "检修员甲")
        self.assertEqual(restored["复核回执"], receipt)
        for untouched in (sibling, q34):
            row = self.flags.get_entry(untouched["id"])
            self.assertEqual(row["status"], "已确认")
            self.assertNotIn("复核决定", row)

        applied = apply_batch(batch["id"])
        self.assertEqual(applied["dispositions"][0]["state"], "已办结")
        closed = self.anomalies.get_entry(anomaly["id"])
        self.assertEqual(closed["status"], "已撤回")
        self.assertEqual(closed["复核回执"], receipt)
        self.assertEqual(closed["复核人"], "检修员甲")
        self.assertEqual(closed["负责人"], "值守员乙")
        self.assertIn("结案说明", closed)

    def test_confirmed_anomaly_gets_correction_todo_not_withdrawn(self):
        # 复核签认后值守员并发确认并通报异常，批量消费不能撤回，只能留更正待办
        flag = self.make_flag("RAW-Q33")
        anomaly = self.make_anomaly(action="提交确认")
        batch = self.review(
            "CALI-0001",
            [DecisionItem(flag_id=flag["id"], decision="恢复可用", anomaly_id=anomaly["id"])],
        )
        self.anomalies.run_action(anomaly["id"], "标记异常")  # 值守员确认并通报
        applied = apply_batch(batch["id"])
        self.assertEqual(applied["dispositions"][0]["state"], "已办结")
        self.assertIn("更正待办", applied["dispositions"][0]["result"])

        kept = self.anomalies.get_entry(anomaly["id"])
        self.assertEqual(kept["status"], "已确认")
        self.assertTrue(kept["pending"])
        todo = kept["更正待办"]
        self.assertEqual(todo["状态"], "待办理")
        self.assertEqual(todo["复核人"], "检修员甲")
        self.assertEqual(todo["来源回执"], batch["receipt"])

        # 更正待办能继续办理，办理后留痕，仍找得到复核人与负责人
        handled, _ = self.anomalies.run_action(anomaly["id"], "撤回记录")
        self.assertEqual(handled["status"], "已撤回")
        self.assertEqual(handled["更正待办"]["状态"], "已办理")
        self.assertEqual(handled["更正待办"]["办理动作"], "撤回记录")
        self.assertEqual(handled["复核人"], "检修员甲")
        self.assertEqual(handled["负责人"], "值守员乙")

    def test_retry_only_fills_failed_items(self):
        signed_flag = self.make_flag("RAW-D1")
        waiting_flag = self.make_flag("RAW-D2", action="提交确认")  # 待确认，暂不可复核
        batch = self.review(
            "CALI-0001",
            [
                DecisionItem(flag_id=signed_flag["id"], decision="保持拒用"),
                DecisionItem(flag_id=waiting_flag["id"], decision="恢复可用"),
            ],
        )
        first, second = batch["items"]
        self.assertEqual(first["state"], "已签认")
        self.assertEqual(second["state"], "待重试")
        self.assertIn("待确认", second["result"])

        self.flags.run_action(waiting_flag["id"], "添加标记")
        retried = retry_batch(batch["id"])
        first_again, second_again = retried["items"]
        self.assertEqual(second_again["state"], "已签认")
        self.assertEqual(self.flags.get_entry(waiting_flag["id"])["status"], "已撤回")
        # 已签认的决定不被重试改动
        self.assertEqual(first_again["signed_at"], first["signed_at"])
        kept = self.flags.get_entry(signed_flag["id"])
        self.assertEqual(kept["status"], "已确认")
        self.assertEqual(kept["复核决定"], "保持拒用")

    def test_apply_retries_only_failed_dispositions(self):
        flag_ok = self.make_flag("RAW-E1")
        flag_lost = self.make_flag("RAW-E2")
        anomaly = self.make_anomaly(action="提交确认")
        batch = self.review(
            "CALI-0001",
            [
                DecisionItem(flag_id=flag_ok["id"], decision="恢复可用", anomaly_id=anomaly["id"]),
                DecisionItem(flag_id=flag_lost["id"], decision="恢复可用", anomaly_id=99999),
            ],
        )
        applied = apply_batch(batch["id"])
        done, failed = applied["dispositions"]
        self.assertEqual(done["state"], "已办结")
        self.assertEqual(failed["state"], "待重试")
        self.assertIn("99999", failed["result"])

        again = apply_batch(batch["id"])
        done_again, failed_again = again["dispositions"]
        self.assertEqual(done_again["applied_at"], done["applied_at"])
        self.assertEqual(failed_again["state"], "待重试")

    def test_batch_validation(self):
        own = self.make_flag("RAW-V1", calibration="CALI-0001")
        other = self.make_flag("RAW-V2", calibration="CALI-0002")
        with self.assertRaises(HTTPException) as error:
            self.review("CALI-9999", [DecisionItem(flag_id=own["id"], decision="恢复可用")])
        self.assertEqual(error.exception.status_code, 404)
        with self.assertRaises(HTTPException) as error:
            self.review(
                "CALI-0001",
                [
                    DecisionItem(flag_id=own["id"], decision="恢复可用"),
                    DecisionItem(flag_id=other["id"], decision="保持拒用"),
                ],
            )
        self.assertEqual(error.exception.status_code, 409)
        self.assertIn("CALI-0002", error.exception.detail)
        with self.assertRaises(HTTPException) as error:
            self.review("CALI-0001", [DecisionItem(flag_id=99999, decision="恢复可用")])
        self.assertEqual(error.exception.status_code, 409)
        with self.assertRaises(HTTPException) as error:
            self.review(
                "CALI-0001",
                [
                    DecisionItem(flag_id=own["id"], decision="恢复可用"),
                    DecisionItem(flag_id=own["id"], decision="保持拒用"),
                ],
            )
        self.assertEqual(error.exception.status_code, 409)
        with self.assertRaises(HTTPException) as error:
            retry_batch(99999)
        self.assertEqual(error.exception.status_code, 404)

    def test_batches_listed_by_calibration(self):
        flag = self.make_flag("RAW-L1")
        batch = self.review("CALI-0001", [DecisionItem(flag_id=flag["id"], decision="保持拒用")])
        listed = list_batches(calibration="CALI-0001")
        self.assertEqual([row["id"] for row in listed], [batch["id"]])
        self.assertEqual(listed[0]["item_count"], 1)
        self.assertEqual(list_batches(calibration="CALI-0002"), [])
        self.assertEqual(get_batch(batch["id"])["receipt"], batch["receipt"])


if __name__ == "__main__":
    unittest.main()

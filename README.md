# 桥梁结构监测数据总线服务

接收各桥址传感器上报的位移、应变与振动数据，按桥梁分段和采集周期归集，将分析批次结果推送至第三方评估平台。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

质量标记支持按检定批量复核：`POST /api/review/batches` 以 `{"calibration":"CALI-0001","reviewer":"检修员甲","decisions":[{"flag_id":4,"decision":"恢复可用","anomaly_id":4}]}` 登记同一次检定形成的一组决定，逐条签认并返回逐项结果；`POST /api/review/batches/{id}/retry` 只补失败项，不改已签认的决定；`POST /api/review/batches/{id}/apply` 由异常检测消费误报处置清单——尚未办结的异常按本轮决定结案，已确认并通报的异常不被批量撤回，改为留下可继续办理的更正待办，复核人与负责人均留痕。

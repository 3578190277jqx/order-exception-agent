# Order Exception Agent · 跨境订单异常审批工作台

**已付款、超时未发货，重复推送了 8 次，运营应该看到几张工单？** 本项目给每个店铺的每个订单保留一份最新快照，异常处理建议和审批历史都可追溯。重启后仍可继续审批。如果新消息显示已经发货，旧页面的确认操作会失效。

这是一个本地 Python CLI 原型，默认只用标准库、合成数据和规则模板。可选 Ollama 只负责从允许的内部核查动作中选一个。模型不能批准、退款、改库存、发邮件或向店铺写回。**项目没有任何真实履约或消息发送接口。**

## 90 秒演示

使用 Python 3.11+（本机测试环境为 Windows、Python 3.14.6），在仓库根目录执行。默认离线，无需安装包、配置密钥或启动数据库。

```powershell
python -X utf8 -m order_agent demo
```

演示使用内存数据库，不污染已有工单：

| 样例 | 结果 | 可以解释的原因 |
| --- | --- | --- |
| demo / A-101，付款后 51 小时未发货，时限 48 小时 | pending，待审批 | 付款时间、应发货时间、快照时间、库存与英文草稿一起展示 |
| 重复投递相同消息 | duplicate | 不重复开单、不改版本 |
| demo / B-202，库存缺失 | manual，转人工 | 不把未知当作缺货，不生成面向顾客的草稿 |
| 批准第一单 | approved | 只在本地记下这个决定，对外发送 0 条 |

## 真实进程重启演示

以下每一行都启动一个新进程。第一次执行请用一个未用过的数据库文件名；默认文件为当前目录的 `cases.sqlite3`。以下示例使用 `demo.sqlite3`：

```powershell
python -X utf8 -m order_agent --db demo.sqlite3 ingest examples/overdue.json
python -X utf8 -m order_agent --db demo.sqlite3 ingest examples/overdue.json
python -X utf8 -m order_agent --db demo.sqlite3 list
python -X utf8 -m order_agent --db demo.sqlite3 review demo A-101 approve --version 1
python -X utf8 -m order_agent --db demo.sqlite3 show demo A-101
```

预期最后状态为 `approved`、版本 2，历史只有首次写入和一次审批。将 `approve` 换成 `reject` 可驳回一张仍待处理的工单；已处理的旧版本重复审批会以退出码 2 拒绝。审批版本取自最新的 `show` 或 `list`，不是固定填 1。

## 数据契约与边界

输入不是原始 Shopify Webhook，而是一个**完整的、已归一化的订单快照**。参看 [模拟 JSON](examples/overdue.json)。每次检查须提供新的快照；没有定时器，单纯等待不会触发重算。

- `shop / order_id / delivery_id`：演示标识，1–80 个字母、数字、点、下划线或短横线。缺标识或 `as_of` 无法定位快照时拒绝入库；禁止客户资料等额外字段。
- `paid_at / as_of`：带时区的 ISO 8601 时间，内部转 UTC。严格满足 `as_of > paid_at + sla_hours` 才算超时，正好到点不算。时限按连续小时计算，不含工作日/节假日口径。
- `payment=paid` 且 `fulfillment=unfulfilled` 才进入时限判定；确认未付款、退款、取消或已发出则清除异常。其余无法判断的状态转人工。
- `available`：当前演示商品的可售数量。0 时建议核对补货；正数时先查拣货；缺失或无效时转人工，不猜测原因。只处理单商品演示，不是多仓拆单引擎。
- `manual` 需人工查证后录入更新的完整快照，不能直接批准。英文草稿不许诺具体发货日期。

## 为什么不会重复审批

1. 同店铺相同 `delivery_id` 的同一负载只处理一次；重用同 ID 却改变内容会报错。不同店铺独立。
2. `(shop, order_id)` 是业务主键。旧快照不回滚新状态；同时间相互矛盾的业务判定转人工；新投递但判定与证据相同保留原审批。库存、事实或规则结果实质变化时重新判定、递增版本。
3. SQLite 的 `BEGIN IMMEDIATE` 将投递登记、工单写入和历史记录放在同一个事务。写历史失败时三者同时回滚。审批只对 `pending` 且版本匹配的工单生效。
4. 模型调用在事务之外。模型建议返回时再次检查当前状态与版本，避免把过时的建议写回；动作会再次通过后端白名单检查。

## 可选：本机模型选择下一步

仅在已自行安装 Ollama、运行本地模型且了解本地服务配置时使用。将示例中的 `LOCAL_MODEL` 换为本机已有模型名，不要使用云端模型。另开一份未审批的合成工单：

```powershell
python -X utf8 -m order_agent --db advice.sqlite3 ingest examples/overdue.json
python -X utf8 -m order_agent --db advice.sqlite3 advise demo A-101 --version 1 --model LOCAL_MODEL
python -X utf8 -m order_agent --db advice.sqlite3 show demo A-101
```

仅 `advise` 请求固定的 `127.0.0.1:11434/api/chat`，传入时限、快照时间、库存与候选动作，不传店铺名、订单号或投递 ID。模型输出受 JSON Schema 与后端白名单双重约束。成功后查看 `source=ollama` 和新版本，再人工审批。网络失败或模型返回不合规时，原工单保持不变。测试采用模拟响应，**不是对真实模型效果的验证**。

## 验证

```powershell
python -B -X utf8 -m unittest discover -s tests -v
```

覆盖并发重投、跨进程恢复审批、注入审计写入失败、跨店铺隔离、超时边界、乱序事件、缺失证据、过期审批及模型输出校验。测试只使用临时数据库和内存数据库。

## 设计参考与限制

- [Shopify：验证投递与重复消息处理](https://shopify.dev/docs/apps/build/webhooks/verify-deliveries)。参考投递标识和持久去重策略。正式接入还要处理原始请求签名校验、可信店铺识别、快照转换和定期对账。参见 [开发店测试数据](https://shopify.dev/docs/apps/build/stores/generated-test-data)。
- [LangGraph：中断与恢复](https://docs.langchain.com/oss/python/langgraph/interrupts)。借鉴等待人工决定后继续的思想；这里是独立 SQLite 状态机，并未安装或运行 LangGraph。
- [Ollama](https://github.com/ollama/ollama) 与 [结构化输出文档](https://docs.ollama.com/capabilities/structured-outputs)。可选本地适配器通过 JSON Schema 限定下一步动作，不把模型输出当事实。

本项目没有 Shopify 实店、外部审批系统、用户身份验证、运营权限管理或生产吞吐量证明。SQLite 文件只适合可信本地演示，不要录入客户个人资料。

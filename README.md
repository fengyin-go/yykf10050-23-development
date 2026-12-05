# 合同审查台

本地NLP模型根据合同条款段落判断风险级别与缺失条款，展示判断依据并将模糊条款交给人工复核。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/routers/lineage.py   标注沿革/归档/验收/复验追溯接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/lineage.py  标签沿革、可恢复归档、复验登记领域逻辑
│   ├── app/services/ledgers.py  生效标签/沿革事件/归档批次/复验台账服务
│   ├── app/services/base.py     共享服务骨架
│   └── app/store.py          内存仓库（可重入事务 + 跨模块单事务 + 独立断点事务）
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 合同登记 | `contract` | 合同 | 合同编号、合同名称、签约主体 |
| 条款抽取 | `clause` | 条款 | 条款编号、条款内容、条款分类 |
| 风险模型 | `risk_model` | 风险模型 | 模型版本、训练样本、准确率值 |
| 风险评估 | `risk_result` | 风险评估 | 评估编号、条款编号、风险等级 |
| 人工复核 | `review` | 人工复核 | 复核编号、原评估结果、复核意见 |
| 条款模板 | `template` | 条款模板 | 模板名称、条款分类、标准表述 |
| 缺失条款 | `gap` | 缺失条款 | 合同编号、缺失类型、影响程度 |
| 签约主体 | `party` | 签约主体 | 主体名称、信用等级、历史纠纷 |
| 期限管理 | `deadline` | 期限 | 期限编号、起算日期、截止日期 |
| 修订记录 | `amendment` | 修订记录 | 修订编号、修订内容、修订原因 |
| 关键词库 | `keyword` | 关键词 | 关键词、风险权重、匹配模式 |
| 训练样本 | `train_data` | 训练样本 | 样本编号、条款原文、标注结果 |
| 版本比对 | `compare` | 版本比对 | 比对编号、源版本号、目标版本 |
| 法规库 | `statute` | 法规 | 法规编号、法规名称、发布单位 |
| 纠错反馈 | `feedback` | 纠错 | 纠错编号、原预测项、正确结果 |
| 义务矩阵 | `obligation` | 义务矩阵 | 义务编号、责任主体、义务内容 |
| 违约金条款 | `penalty` | 违约金 | 条款编号、触发条件、计算方式 |
| 历史合同 | `history` | 历史合同 | 合同编号、合同摘要、履行状态 |
| 批量审核 | `batch` | 批量审核 | 批次编号、合同数量、审核进度 |
| 审核报告 | `report` | 审核报告 | 报告编号、合同编号、风险汇总 |
| 生效标签台账 | `sample_label` | 标签 | 标签值、标签状态、原标签依据（只读） |
| 标注沿革事件 | `label_event` | 沿革事件 | 事件类型、原/新标签值、关联纠错/归档/验收（只追加） |
| 归档批次 | `label_archive` | 归档批次 | 目标标签、已处理/待处理标签、中断与完成时间（只读） |
| 复验登记 | `revalidation` | 复验 | 原始等级、当前标签、关联验收、原始评估定位 |

## 标注沿革办理路径

训练样本被纠正后，原标签不会被覆盖，而是落到独立台账，形成可追溯的完整办理路径：

- **生效标签台账（`sample_label`）**：样本确认把人工标注登记为「生效」标签并固化
  「原标签依据」（关联的风险评估 id/编号、原始等级、置信度）。纠错确认把旧标签置为
  「已作废」、新标签置为「生效」，旧标签永不物理删除；归档后变为「已归档」，恢复后还原。
- **标注沿革事件（`label_event`）**：只追加事件流，标签登记、标签纠正、标签归档、
  标签恢复、复验登记、模型验收、归档中断/恢复/完成每次实际生效变更都留痕。同一片段
  两份方向相反的纠错会记录两次实际生效变更。
- **可恢复归档（`label_archive` + 训练样本动作）**：`归档标签` 走两阶段——先独立事务
  持久化批次断点，再逐标签独立事务提交。中断时已归档标签与断点不回滚，批次落为「已中断」；
  `归档重试` 只续跑「待处理标签」；`恢复标签` 把已完成批次的标签还原到归档前状态。
  归档范围仅含「已作废」旧标签，当前生效标签始终保持活跃。
- **模型验收（风险模型 `模型确认`）**：只读取「生效」标签，显式排除「已作废/已归档」，
  并把采用瞬间的标签与配套评估固化为模型行内不可变 `验收快照`。历史验收不随后续
  纠正/归档变化，刷新或重新进入工作台仍与采用时资料一致。
- **纠错追溯与复验（`feedback` 纠错确认 → `revalidation`）**：确认纠错时沿标签链核对
  当前生效标签及其配套评估，按条款原文回溯引用过该片段的历史验收，并针对同一片段登记
  复验（固化原始等级与原始评估定位），形成当前待复验范围；`复验办结` 后离开待复验范围，
  记录仍保留可查。

### 追溯接口（路由层只读，不做业务判断）

| 接口 | 用途 |
| --- | --- |
| `GET /api/lineage/samples/{sample_id}` | 单样本办理路径：标签链、沿革事件、归档批次、复验登记 |
| `GET /api/lineage/labels/active` | 当前生效标签清单（新验收允许纳入的范围） |
| `GET /api/lineage/feedback/{feedback_id}` | 纠错反馈 → 旧标签/原依据/历史验收/复验的追溯视图 |
| `GET /api/lineage/models/{model_id}/acceptance` | 历史验收固化快照 |
| `GET /api/lineage/revalidation/pending` | 当前待复验范围 |
| `POST /api/lineage/archives/{batch_id}/retry` | 归档中断后按断点续跑 |

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message, entry }`，
  动作请求体支持 `{ action, remark, values }`，`values` 用于携带动作参数（如归档、关联信息）。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。
- 沿革四个台账模块（`sample_label`/`label_event`/`label_archive`/`revalidation`）由
  `app/services/lineage.py` 在事务内统一写入，通用资源动作不可直接改写（复验办结除外）。
- 写事务支持可重入：服务层嵌套调用并入同一事务、同一快照，由最外层统一提交；
  归档的分步断点通过 `store.standalone_edit` 独立连接提交，故障不回滚已落库步骤。

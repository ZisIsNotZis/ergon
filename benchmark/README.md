# Ergon 评测素材

20 个岗位都有合成素材，包括下面的七个基础场景和[十三个工业装备场景](industrial-equipment/README.md)。测试从朴素描述到三次交付时，按[对话评测流程](journeys/README.md)使用[岗位画像](journeys/cases.md)扮演并分批上传资料，按[独立评审手册](journeys/rubric.md)试用成品和评分。[真实试用与复跑结果](journeys/RESULTS.md)记录操作证据。

基础场景中的 `brief.txt` 或 `prompt.txt` 用于已知规则的生成与回归检查。下面的验收点留给评测者。

| 用例 | 随包素材 | 验收点 |
| --- | --- | --- |
| [排程](scheduling) | 设备台账、具名工单和后续工单 CSV、急单指令 | R90 在 M2 13–15 完工且不动其他工单。检修规则 M1 12–16 持久化。第二批只调整 N02，全部按期。 |
| [平面设计](design) | 可编辑竖版 SVG、需求和局部反馈 | 标题和必填文案齐全、时间视觉优先、标志保留，竖版和横版各自可编辑，人工看裁切和可读性。 |
| [三维布线](wiring) | 毫米制箱体、端口、卡扣、禁区和三维路径 JSON | H1 两端保持不变，逐段与禁区做相交检查，长度 ≤ 600 mm，至少经过一个可用卡扣。俯视和侧视来自同一路径。 |
| [PCB layout](pcb) | KiCad 空走线板、网表、安装边反馈 | 网表一致，走线连通，元件与铜皮满足板边和右侧 3 mm 禁区要求。用 KiCad 检查，再人工查看布置。 |
| [采购](procurement) | 三家供应商报价 CSV、到货和库存变更 | 初始木桥最便宜，120 套含税运合计 3354.40 元。变更后北辰单独供货最便宜，120 套合计 3384.00 元。校验起订量、可交付量和税运。 |
| [会计](accounting) | 采购、收货、发票和冲销更正 CSV | INV-02 超开 3 件，INV-03 单价高 0.01 元。更正后只剩 INV-02 异常，保留 INV-03 的历史。 |
| [数据标注](annotation) | 合成托盘 PNG、候选边界框 | 首轮应有三个完整箱子，候选漏掉左下完整箱。用 IoU 检查位置，第二轮新增裁切箱并标记 truncated。 |

排程 Web 试用上传 `equipment.csv` 和 `work_orders.csv`，之后可以导入 `followup_orders.csv`。精简的 `orders.csv` 和 `next.csv` 是可替换的小型输入。

模糊描述和混合附件的试用可直接使用 `scheduling/机台交接.pdf` 与 `scheduling/白班派工.xlsx`。两份材料与排程样例对应，但表头和格式有意不同。

多工序试用样例 [多工序排程](scheduling/aps) 包含 6 台设备、4 张工单、15 道工序，给 Agent 的文件是工艺设备交接 PDF 和多工序派工 Excel。保留其他安排时，轴承座急单需经过精车、铣加工、回火、终检。检修中的卧式加工中心不可用，夹具总成的两条独立工序在入炉前汇合。验收要求急单四道工序均排定，18:00 完工且已有安排未变。

## 从空工作区生成

从仓库根目录运行 `PYTHONPATH=. .venv/bin/python benchmark/generate_workspaces.py scheduling-multiday --workspace-root .tmp/ergon-eval`。可换成 `procurement`、`accounting`、`annotation`、`design`、`pcb` 或 `wiring`。创建后，Git 和会话轨迹均保存在所选目录下该工作区的文件夹内。首页澄清需要交互时，用上文的对话试用流程接续。

用 `scheduling-role` 可以只给计划员的口头描述，由 Agent 自己准备试用数据。复测时换一个空的 `--workspace-root`，用 `--title '海岬装备排程'` 指定名称。这样可对比多次独立生成，并保留各自的轨迹和版本。

## 岗位工作验收

按[独立评审手册](journeys/rubric.md)从应用的真实界面完成任务并留存结果。评测者可把导出结果归一化后做数值检查。以排程为例，从仓库运行 `.venv/bin/python benchmark/scheduling/make_scale.py .tmp/ergon-scale`，生成 96 台设备、1000 张工单、3750 道工序及 16 条已承诺安排。时间从计划首日零点起算。

用 `.venv/bin/python benchmark/scheduling/check_plan.py <equipment.csv> <routes.csv> <plan.csv>` 检查导出的排产结果。评测用 `plan.csv` 列为 `id,machine,start_minutes,end_minutes`，只用于归一化结果。若存在未排工序，用 `--pending pending.csv` 传入交接里明确列出的 `id,reason`。对临时停机可用 `--blackouts` 提交同样从计划首日零点计时的 `id,machine,start_minutes,end_minutes`。检查覆盖设备能力、维护状态、时长、前后序、已承诺安排与资源冲突，并分别列出待排和超期工单。正式工作区可以用自己适合的存储和文件格式。

标注规模素材可运行 `.venv/bin/python benchmark/workday/make_annotation_batch.py .tmp/annotation-scale --count 48`。每次上传其中一份的 `incoming/`，根目录的 `reference-labels.json` 留给独立评审。

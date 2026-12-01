# Ergon

Ergon 是一个本地工作台。点右下角的助手，可以问问题、加资料、创建业务应用或改进当前业务。已创建的业务从顶栏切换，日常操作可以直接在业务页面完成。

## 第一次试用

在 Linux 上，从仓库根目录启动。需要 Python 3、Git 和 bubblewrap。在 Debian/Ubuntu 上，创建虚拟环境还需要 `python3-venv`。发送消息前，请在当前终端设置 `DEEPSEEK_API_KEY`，或在 `~/.pi/agent/auth.json` 中配置 `deepseek.key`。

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m ergon serve
```

1. 打开 [本地工作台](http://127.0.0.1:8795)，点击右下角的 Ergon 助手。想先用样例试试，可以通过回形针上传[工单需求](benchmark/industrial-equipment/kit/first/工单需求.csv)和[库位与在途](benchmark/industrial-equipment/kit/first/库位与在途.csv)。这两份是模拟资料。
2. 发一句日常工作里的话。比如「我负责装配前的齐套检查。帮我做个工作台，让我每天能查哪些工单可以备料、哪些还差料。质检扣住的不能领，在途要赶得上交期。」助手可能先确认业务规则。
3. 打开生成的页面，查 `WO-22`。按样例里较早到期的 `WO-21` 先占用可用库存，`WO-22` 应差 1 个 `SENSOR-1`。对照页面上的需求、库存和在途明细，确认它是怎么算出来的。
4. 下次打开同一个地址，从首页的工作区列表回到这份工作台。在业务页面可以直接处理日常工作，要调整规则或页面时再打开助手。

## 本地配置与维护

本地安装 `agent-browser` 和 Chromium 后，助手可以在独立浏览器预演页面操作。非默认安装可用 `ERGON_BROWSER_DRIVER` 和 `ERGON_BROWSER` 指定两个可执行文件。

默认数据目录是 `~/.ergon`，可通过 `serve --data <目录>` 指定。每个业务在 `workspaces/<编号>` 中保存各自的 Git 仓库、业务数据、附件和轨迹。发布切换 Git 版本，回滚恢复上一发布版本，业务记录独立保存。首页聊天保存在当前进程内，进入工作区才开始持久化。业务模块可以导入、导出和选择性合并。

[设计基准](DESIGN.md)记录产品与架构约定。[三次交付试用](benchmark/journeys/README.md)记录岗位评测、分轮改进、费用与付费运行确认规则。

随包技能位于 `.agents/skills/`。在仓库根目录可用 `npx skills update --project` 更新，或用 `npx skills install --frozen-lockfile --agent codex` 按锁文件恢复。技能内容沿用上游，业务工作区另存自己的技能。

## 许可证与反馈

Ergon 采用 [GNU AGPL v3.0](LICENSE)。随附第三方组件的许可声明保留在各自目录。

如果试用时遇到问题，可以在 [GitHub Issues](https://github.com/ZisIsNotZis/ergon/issues) 提交复现步骤、Ergon 版本和操作系统。请用合成资料复现，提交前移除凭据和业务数据。

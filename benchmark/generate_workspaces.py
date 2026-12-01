"""Generate a new project from the home conversation using only the benchmark brief and attachments."""
import argparse
import base64
import json
from pathlib import Path
from ergon.apps import Workspaces
from ergon.harness import Harness

FIXTURES = Path(__file__).resolve().parent
SCHEDULING_ROLE = (
    "我是一个智能制造装备公司的计划员，我每天的工作就是。首先检查设备状态。"
    "然后检查。今天新来的工单，然后。根据设备状态，把工单排到合适的设备上面。"
    "请帮我造一套适合于我的系统。顺便帮我造一些数据，我体验一下。"
)
ATTACHMENTS = {
    "accounting": ("purchase_orders.csv", "invoices.csv", "receipts.csv", "corrections.csv"),
    "annotation": ("tray.png", "candidates.json"),
    "design": ("poster.svg",),
    "pcb": ("led.kicad_pcb", "nets.csv"),
    "wiring": ("scene.json",),
}


def case(name):
    if name == "scheduling-role":
        return SCHEDULING_ROLE, []
    if name in ATTACHMENTS:
        folder = FIXTURES / name
        return (folder / "brief.txt").read_text(), [folder / file for file in ATTACHMENTS[name]]
    if name == "procurement":
        folder = FIXTURES / "procurement"
        return ("我是做采购的，想做个以后同事也能用的比价工作台。这里是平时会遇到的一单，拿它试。\n"
                + (folder / "brief.txt").read_text()), [folder / "quotes.csv"]
    folder = FIXTURES / "scheduling" / "aps"
    prompt = (
        "我负责车间派工。每天先看设备和订单，确认在修设备不能用，急件优先，"
        "多个工序得照顺序，夹具那种分支要等前面都干完。我想知道每个整单预计几点能交，"
        "方便直接试排、确认后保存，也能查每个设备被哪些活占着。"
        "请根据资料做工作台，我要能改工单交期和设备状态。"
    )
    if name == "scheduling-multiday":
        prompt += (
            " 表里已有设备和开工时间的工序是当前承诺，不能自动挪动。"
            "先验证今天白班 08:00–18:00，再允许切到 24 小时三班倒，把后几天也排上，"
            "能保存并查看完整时间线。交期从计划首日零点起算。"
        )
    return prompt, [folder / "equipment.csv", folder / "routes.csv"]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("case", choices=("scheduling-role", "scheduling", "scheduling-multiday",
                                         "procurement", *ATTACHMENTS))
    parser.add_argument("--workspace-root", type=Path, required=True)
    parser.add_argument("--title", help="Ask Ergon to create the workspace with this title.")
    parser.add_argument("--brief", type=Path, help="Use this user brief in place of the case default.")
    parser.add_argument("--attachment", type=Path, action="append", default=[])
    args = parser.parse_args()
    prompt, files = case(args.case)
    if args.brief:
        prompt = args.brief.read_text()
    if args.attachment:
        files = args.attachment
    store = Workspaces(args.workspace_root)
    home = store.get("home")
    harness = Harness(store)
    inputs = [{"name": path.name, "base64": base64.b64encode(path.read_bytes()).decode()} for path in files]
    prompt += " 请建立一个以后日常使用的业务工作台。"
    if args.title:
        prompt += f" 工作区名称用「{args.title}」。"
    identifier = harness.submit(home, prompt, files=inputs)
    print(json.dumps({"round": identifier}), flush=True)
    result = harness.execute(home, identifier)
    created = (result or {}).get("handoff", {}).get("workspace")
    if created:
        result = harness.execute(store.get(created), identifier)
    print(json.dumps({"workspace": created, **(result or {})}, ensure_ascii=False))



if __name__ == "__main__":
    main()

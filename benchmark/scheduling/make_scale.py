"""Generate repeatable high-volume scheduling inputs and optional shift documents."""

import argparse
import csv
from pathlib import Path
from random import Random


def write_shift_documents(directory, equipment, routes):
    from openpyxl import Workbook, load_workbook
    import pymupdf

    template = Path(__file__).with_name("aps") / "多工序派工.xlsx"
    with template.open("rb") as stream:
        original = load_workbook(stream, read_only=True)
        title = original.active.title
        header = next(original.active.values)
        original.close()
    workbook = Workbook(write_only=True)
    sheet = workbook.create_sheet(title)
    sheet.append(header)
    for row in routes:
        start = row["start_minutes"]
        sheet.append([row["id"], row["job"], row["name"], row["process"], row["capability"],
                      row["after"], row["customer"], row["machine"], start / 60 if start != "" else None,
                      row["duration_minutes"] / 60, row["due_minutes"] / 60, row["priority"]])
    workbook.save(directory / "多工序派工.xlsx")

    with pymupdf.open() as document:
        rows_per_page = 32
        for offset in range(0, len(equipment), rows_per_page):
            page = document.new_page()
            page.insert_text((42, 44), "车间设备交接｜白班 08:00—18:00", fontname="china-s", fontsize=12)
            for index, machine in enumerate(equipment[offset:offset + rows_per_page]):
                line = (f"{machine['id']}  {machine['name']}，可做{machine['kind']}，"
                        f"当前{machine['status']}，{machine['owner']}负责。")
                page.insert_text((42, 70 + 21 * index), line, fontname="china-s", fontsize=10)
        document.save(directory / "工艺设备交接.pdf")


def generate(directory, *, documents=False):
    random = Random(641)
    groups = [
        ("C", "数控车床", "车削", 28),
        ("M", "加工中心", "铣削", 36),
        ("H", "热处理炉", "热处理", 12),
        ("Q", "三坐标检测台", "终检", 20),
    ]
    equipment = [
        {"id": f"{prefix}{index:02d}", "name": f"{label} {prefix}{index:02d}",
         "kind": capability, "status": "可用" if index != count else "检修",
         "owner": f"{capability}班组-{(index - 1) // 6 + 1}"}
        for prefix, label, capability, count in groups
        for index in range(1, count + 1)
    ]
    orders, routes = [], []
    for index in range(1000):
        job = f"S{index + 1:04d}"
        quantity = random.randint(4, 32)
        customer = f"客户-{index % 36 + 1:02d}"
        due = ((index % 6) + 1) * 1440 + 1080
        priority = "加急" if index % 14 == 0 else "普通"
        product = ("轴套", "连接法兰", "夹具底座")[index % 3]
        orders.append({"id": job, "name": product, "quantity": quantity, "customer": customer,
                       "due_minutes": due, "priority": priority})
        stages = [("粗车", "车削", 18 + quantity * 2),
                  ("铣基准面", "铣削", 22 + quantity * (2 if index % 3 else 3))]
        if index % 4:
            stages.append(("回火与冷却", "热处理", 90 + (quantity // 10) * 10))
        stages.append(("尺寸终检", "终检", 12 + quantity))
        predecessor = ""
        for step, (process, capability, duration) in enumerate(stages, 1):
            operation = f"{job}-{step * 10}"
            locked = step == 1 and index < 16
            routes.append({"id": operation, "job": job, "name": f"{product} · {process}",
                           "process": process, "capability": capability, "after": predecessor,
                           "customer": customer, "machine": f"C{index + 1:02d}" if locked else "",
                           "start_minutes": 480 if locked else "", "duration_minutes": duration,
                           "due_minutes": due, "priority": priority})
            predecessor = operation
    directory.mkdir(parents=True, exist_ok=True)
    for filename, rows in (("equipment.csv", equipment), ("orders.csv", orders), ("routes.csv", routes)):
        with (directory / filename).open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
    if documents:
        write_shift_documents(directory, equipment, routes)
    return len(equipment), len(orders), len(routes)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--documents", action="store_true", help="Also write workbook and PDF inputs.")
    args = parser.parse_args()
    machines, orders, operations = generate(args.directory, documents=args.documents)
    print(f"{machines} machines, {orders} orders, {operations} operations")

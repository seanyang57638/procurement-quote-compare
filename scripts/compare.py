"""Run a standardized supplier quotation batch and write a versioned report."""
import argparse
import json
import sys
from pathlib import Path
from pricing import compare
from report import TEMPLATE, export_xlsx


def main():
    parser = argparse.ArgumentParser(description="采购报价比较与补充答复重算")
    parser.add_argument("input", type=Path, help="结构化需求与原始报价 JSON")
    parser.add_argument("--updates", type=Path, help="按时间排序的补充事件 JSON")
    parser.add_argument("--out", type=Path, required=True, help="结果工作簿 .xlsx")
    args = parser.parse_args()
    if args.out.resolve() in [p.resolve() for p in (args.input, args.updates, TEMPLATE) if p]:
        parser.error("输出路径与输入或母版冲突")
    try:
        doc = json.loads(args.input.read_text(encoding="utf-8-sig"))
        events = json.loads(args.updates.read_text(encoding="utf-8-sig")) if args.updates else []
        if not isinstance(events, list):
            raise ValueError("补充答复文件必须为数组")
        result = compare(doc, events)
        export_xlsx(result, args.out)
    except (OSError, ValueError) as exc:
        parser.exit(2, f"生成失败：{exc}\n")
    print(f"{len(result['summary'])} 个 SKU，{len(result['rows'])} 条报价，{len(events)} 条补充。")
    for s in result["summary"]:
        who = "、".join(r["q"]["supplier"] for r in s["winners"])
        amount = f"{s['best']:.2f} {result['currency']}" if s["best"] is not None else "—"
        print(f"{s['item']['sku']}  {who or '—'}  {amount}  {s['verdict']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

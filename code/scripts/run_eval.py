"""评测 CLI：跑 E1 / E3 / E4 / E5_no_status 消融实验，输出明细 CSV 与评测报告。

用法（在仓库根目录执行，无需设置 PYTHONPATH）：
    python code/scripts/run_eval.py --groups E4 --limit 5            # 冒烟小测
    python code/scripts/run_eval.py --groups E1,E3,E4,E5_no_status   # 全量消融
    python code/scripts/run_eval.py --groups E4 --skip-judge         # 只看检索指标

评测全程以 persist=False 调用 run_query()；脚本会在运行前后核对 MongoDB chat_history / qa_logs
的文档数，一旦发现新增即判定失败（防止评测数据污染线上库）。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parents[1]
PROJECT_ROOT = CODE_DIR.parent
sys.path.insert(0, str(CODE_DIR / "src"))

from config.mongo_config import (  # noqa: E402
    CHAT_HISTORY_COLLECTION,
    DOCUMENTS_COLLECTION,
    QA_LOGS_COLLECTION,
)
from db import mongo_client  # noqa: E402
from eval.runner import (  # noqa: E402
    EXPERIMENT_CONFIGS,
    export_details_csv,
    format_comparison_table,
    generate_markdown_report,
    load_dataset,
    run_experiment,
    validate_dataset,
)
from models import embedder  # noqa: E402
from tool.logger import get_logger  # noqa: E402

logger = get_logger(__name__)

DEFAULT_OUT_DIR = PROJECT_ROOT / "03-评测"
DEFAULT_GROUPS = "E1,E3,E4,E5_no_status"


def _mongo_counts() -> dict[str, int]:
    """统计 chat_history 与 qa_logs 的文档总数，用于评测前后比对。"""
    db = mongo_client.get_db()
    return {
        name: db[name].count_documents({})
        for name in (CHAT_HISTORY_COLLECTION, QA_LOGS_COLLECTION)
    }


def _print_dataset_stats(dataset: list[dict]) -> None:
    counts: dict[str, int] = {}
    for item in dataset:
        counts[item["type"]] = counts.get(item["type"], 0) + 1
    print(f"评测集: {len(dataset)} 条 | " + "  ".join(f"{k}={v}" for k, v in counts.items()))


def main() -> int:
    parser = argparse.ArgumentParser(description="金融知识库问答系统评测与消融实验")
    parser.add_argument("--dataset", default=str(DEFAULT_OUT_DIR / "eval_dataset.json"), help="评测集 JSON 路径")
    parser.add_argument("--groups", default=DEFAULT_GROUPS, help="逗号分隔的实验组，默认 E1,E3,E4,E5_no_status")
    parser.add_argument("--limit", type=int, default=0, help="只跑前 N 题（冒烟小测用），0 表示全量")
    parser.add_argument("--skip-judge", action="store_true", help="跳过 LLM 判分，只算检索与路由指标")
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR), help="明细 CSV 与评测报告的输出目录")
    args = parser.parse_args()

    groups = [g.strip() for g in args.groups.split(",") if g.strip()]
    unknown = [g for g in groups if g not in EXPERIMENT_CONFIGS]
    if not groups or unknown:
        parser.error(f"未知实验组: {unknown or '空'}，可选: {', '.join(EXPERIMENT_CONFIGS)}")

    dataset = load_dataset(args.dataset)
    db = mongo_client.get_db()
    known_titles = [d["file_title"] for d in db[DOCUMENTS_COLLECTION].find({}, {"file_title": 1, "_id": 0})]
    problems = validate_dataset(dataset, known_titles)
    if problems:
        print("[ERROR] 评测集校验未通过:")
        for problem in problems:
            print(f"  - {problem}")
        return 1
    if args.limit and args.limit > 0:
        dataset = dataset[: args.limit]
    _print_dataset_stats(dataset)

    # 预热 bge-m3：首次加载 15~30 s，不计入延迟统计
    try:
        embedder.encode_query("预热")
    except Exception as exc:
        print(f"[ERROR] bge-m3 预热失败，无法评测: {exc}")
        return 1

    before = _mongo_counts()
    logger.info("评测前 MongoDB 文档数: %s", before)

    summaries: dict[str, dict] = {}
    all_records: list[dict] = []
    for group in groups:
        records, summary = run_experiment(group, dataset, skip_judge=args.skip_judge)
        summaries[group] = summary
        all_records.extend(records)
        print(
            f"[{group}] 完成 {len(records)} 题 | Recall@5={summary['recall_at_5']} MRR={summary['mrr']} "
            f"要点覆盖率={summary['key_points_coverage']} 引用正确率={summary['citation_accuracy']}"
        )

    after = _mongo_counts()
    logger.info("评测后 MongoDB 文档数: %s", after)

    print("\n===== 消融实验对比总表 =====")
    print(format_comparison_table(summaries))

    print("\n===== 落库污染核对（persist=False）=====")
    polluted = False
    for name, count_before in before.items():
        delta = after[name] - count_before
        polluted = polluted or delta != 0
        print(f"  {name}: {count_before} -> {after[name]}（{'新增 ' + str(delta) + ' 条，异常' if delta else '无新增'}）")

    out_dir = Path(args.out_dir)
    csv_path = out_dir / "eval_details.csv"
    report_path = out_dir / "评测报告.md"
    export_details_csv(all_records, str(csv_path))
    generate_markdown_report(summaries, all_records, str(report_path))
    print(f"\n明细 CSV : {csv_path}")
    print(f"评测报告 : {report_path}")

    if polluted:
        print("[ERROR] 评测期间 chat_history / qa_logs 出现新增文档，请检查 persist 参数！")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())

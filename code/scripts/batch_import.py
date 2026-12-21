"""批量导入 资料/raw 下的混放文件；全部导入后对照 资料登记表.csv 统计自动分类准确率。

用法（在仓库根目录执行，无需设置 PYTHONPATH）：
    python code/scripts/batch_import.py --smoke                  # 自动挑 1 PDF + 1 DOCX + 1 TXT 小测
    python code/scripts/batch_import.py                          # 全量导入并输出评测统计
    python code/scripts/batch_import.py --limit 3                # 只导入前 3 份
    python code/scripts/batch_import.py --file 资料/raw/xxx.pdf  # 单文件重跑（验证幂等）
    python code/scripts/batch_import.py --file ... --force-reparse  # 忽略解析缓存重新解析

说明：doc_type / status / effective_date / source_org 全部由导入链路 n3 的 qwen-flash 自动判定；
资料登记表.csv 只在导入全部结束后用于统计评测指标，导入链路本身不读取它。
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import sys
import time
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parents[1]
PROJECT_ROOT = CODE_DIR.parent
sys.path.insert(0, str(CODE_DIR / "src"))

from config.milvus_config import CHUNKS_COLLECTION  # noqa: E402
from db import milvus_client, mongo_client  # noqa: E402
from import_processor.graph import run_import  # noqa: E402

RAW_DIR = PROJECT_ROOT / "资料" / "raw"
TRUTH_CSV = PROJECT_ROOT / "资料" / "资料登记表.csv"
SUPPORTED_EXTS = (".pdf", ".docx", ".md", ".txt")


def _list_raw_files() -> list[Path]:
    if not RAW_DIR.is_dir():
        print(f"[ERROR] 资料目录不存在: {RAW_DIR}")
        return []
    return sorted(
        (p for p in RAW_DIR.iterdir() if p.is_file() and p.suffix.lower() in SUPPORTED_EXTS),
        key=lambda p: p.name,
    )


def _pick_smoke_files() -> list[Path]:
    """每种格式挑体积最小的一份，凑齐 1 PDF + 1 DOCX + 1 TXT。"""
    files = _list_raw_files()
    picked: list[Path] = []
    for ext in (".pdf", ".docx", ".txt"):
        candidates = [p for p in files if p.suffix.lower() == ext]
        if candidates:
            picked.append(min(candidates, key=lambda p: p.stat().st_size))
    return picked


def _file_md5(path: Path) -> str:
    digest = hashlib.md5()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _milvus_count_by_md5(file_md5: str) -> int:
    """统计 fin_chunks 中某 file_md5 的切片数（Milvus 查询有秒级延迟，轮询几次）。"""
    client = milvus_client.get_client()
    if not client.has_collection(CHUNKS_COLLECTION):
        return 0
    count = 0
    for _ in range(10):
        count = len(
            client.query(
                collection_name=CHUNKS_COLLECTION,
                filter=f'file_md5 == "{file_md5}"',
                output_fields=["chunk_id"],
            )
        )
        time.sleep(1)
        if count:
            break
    return count


def _total_chunks() -> int:
    """全库总切片数：按 documents.chunk_count 汇总。"""
    total = 0
    for doc in mongo_client.get_db()["documents"].find({}, {"chunk_count": 1, "_id": 0}):
        total += int(doc.get("chunk_count") or 0)
    return total


def _milvus_count() -> int:
    """fin_chunks 的实际切片数（按主键查询）。

    统计接口的 row_count 在数据压缩前可能把已删除的切片也算进去，与实际条数不一致，所以不用它。
    """
    client = milvus_client.get_client()
    if not client.has_collection(CHUNKS_COLLECTION):
        return 0
    count = 0
    for _ in range(5):
        count = len(
            client.query(collection_name=CHUNKS_COLLECTION, filter="chunk_id > 0", output_fields=["chunk_id"])
        )
        if count >= _total_chunks():
            break
        time.sleep(1)  # 写入后查询有秒级延迟
    return count


def _import_one(path: Path, force_reparse: bool) -> dict:
    start = time.time()
    state = run_import(str(path), force_reparse=force_reparse)
    return {
        "path": path,
        "state": state,
        "elapsed": time.time() - start,
        "ok": not state.get("error"),
    }


def _print_result(index: int, total: int, item: dict) -> None:
    path, state = item["path"], item["state"]
    fmt = path.suffix.lower().lstrip(".").upper()
    print(f"[{index:>2}/{total}] {path.name}  ({fmt})  {'成功' if item['ok'] else '失败'}  {item['elapsed']:.1f}s")
    if item["ok"]:
        meta = state.get("meta") or {}
        print(
            f"       doc_type={state.get('doc_type')} | status={meta.get('status')} | "
            f"effective_date={meta.get('effective_date') or '-'} | source_org={meta.get('source_org') or '-'}"
        )
        print(f"       切片 {state.get('inserted_count', 0)} 条")
    else:
        print(f"       错误: {state.get('error')}")


def _load_truth() -> dict[str, dict[str, str]]:
    """读取资料登记表.csv（评测真值表），返回 {文件名: 行}。"""
    if not TRUTH_CSV.is_file():
        print(f"[WARN] 未找到真值表: {TRUTH_CSV}")
        return {}
    with TRUTH_CSV.open(encoding="utf-8-sig", newline="") as f:
        return {row["file_name"].strip(): row for row in csv.DictReader(f) if row.get("file_name")}


def _print_truth_stats(items: list[dict]) -> None:
    truth = _load_truth()
    if not truth:
        return
    by_name = {item["path"].name: item for item in items}

    hits, mismatches, missing = 0, [], []
    for name, item in by_name.items():
        row = truth.get(name)
        if row is None:
            missing.append(name)
            continue
        predicted = item["state"].get("doc_type")
        if predicted == row["doc_type"].strip():
            hits += 1
        else:
            mismatches.append(f"{name}: 真值={row['doc_type'].strip()} 预测={predicted}")
    evaluated = len(by_name) - len(missing)
    print("\n---- 文档自动分类准确率 ----")
    if evaluated:
        print(f"命中 {hits}/{evaluated} = {hits / evaluated * 100:.1f}%")
    else:
        print("没有可对照的文件")
    print("混淆明细:")
    if mismatches:
        for line in mismatches:
            print(f"  - {line}")
    else:
        print("  （无错分）")
    if missing:
        print("真值表中不存在的文件:")
        for name in missing:
            print(f"  - {name}")

    print("\n---- 失效政策识别 ----")
    expired_rows = [r for r in truth.values() if r["status"].strip() == "expired"]
    if not expired_rows:
        print("真值表中没有 status=expired 的文件")
    for row in expired_rows:
        name = row["file_name"].strip()
        item = by_name.get(name)
        if item is None:
            print(f"  - {name}: 本次未导入")
            continue
        predicted = (item["state"].get("meta") or {}).get("status")
        print(f"  - {name}: 预测 status={predicted}（{'识别正确' if predicted == 'expired' else '未识别'}）")


def main() -> int:
    parser = argparse.ArgumentParser(description="批量导入 资料/raw 下的混放文件")
    parser.add_argument("--smoke", action="store_true", help="自动挑 1 PDF + 1 DOCX + 1 TXT 小测")
    parser.add_argument("--limit", type=int, help="只导入前 N 份")
    parser.add_argument("--file", type=str, help="只导入指定文件（用于重跑验证幂等）")
    parser.add_argument("--force-reparse", action="store_true", help="忽略本地解析缓存，重新解析")
    args = parser.parse_args()

    if args.limit is not None and args.limit < 1:
        parser.error("--limit 必须是正整数")

    if args.file:
        mode = "单文件"
        files = [Path(args.file)]
        if not files[0].is_file():
            print(f"[ERROR] 文件不存在: {args.file}")
            return 1
    elif args.smoke:
        mode = "冒烟"
        files = _pick_smoke_files()
    else:
        mode = "全量" if not args.limit else f"前 {args.limit} 份"
        files = _list_raw_files()
        if args.limit:
            files = files[: args.limit]
    if not files:
        print("[ERROR] 没有可导入的文件")
        return 1

    print(f"=== Finance-pro 批量导入 | 模式: {mode} | 文件数: {len(files)} ===")
    single_md5 = _file_md5(files[0]) if args.file else ""
    before_file, before_total = 0, 0
    if args.file:
        before_file, before_total = _milvus_count_by_md5(single_md5), _total_chunks()

    items: list[dict] = []
    for i, path in enumerate(files, 1):
        item = _import_one(path, args.force_reparse)
        items.append(item)
        _print_result(i, len(files), item)

    ok_count = sum(1 for item in items if item["ok"])
    fail_count = len(items) - ok_count
    imported_chunks = sum(int(item["state"].get("inserted_count") or 0) for item in items if item["ok"])

    print("\n==== 导入汇总 ====")
    print(f"总文件数: {len(items)} | 成功: {ok_count} | 失败: {fail_count} | 本次入库切片数: {imported_chunks}")
    print(f"全库总切片数: {_total_chunks()}（Milvus 实际查询: {_milvus_count()}）")

    if args.file:
        after_file = _milvus_count_by_md5(single_md5)
        after_total = _total_chunks()
        print(f"\n---- 幂等核对（file_md5={single_md5}）----")
        print(f"该文件切片数: 导入前 {before_file} → 导入后 {after_file}")
        print(f"全库总切片数: 导入前 {before_total} → 导入后 {after_total}")
    elif not args.smoke:
        _print_truth_stats(items)

    return 0 if fail_count == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

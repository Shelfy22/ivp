"""Synthetic XLSX parser/chunker load test, sampled process RSS; no production connections."""

import argparse
import json
import os
import tempfile
import threading
import time
from pathlib import Path

import openpyxl
import psutil

from ivp_indexer.chunking import chunks
from ivp_indexer.config import Settings
from ivp_indexer.parsers import parse


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--rows", type=int, default=100001)
    parser.add_argument("--output", type=Path, default=Path("benchmark.json"))
    args = parser.parse_args()
    settings = Settings(_env_file=None, api_key="benchmark-no-network")
    process = psutil.Process(os.getpid())
    stop = threading.Event()
    peak = [process.memory_info().rss]

    def sample():
        while not stop.wait(0.01):
            peak[0] = max(peak[0], process.memory_info().rss)

    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder, "synthetic.xlsx")
        book = openpyxl.Workbook(write_only=True)
        sheet = book.create_sheet("Товары")
        sheet.append(["Артикул", "Описание", "Количество", "Цена"])
        for i in range(args.rows):
            sheet.append([f"{i:09}", f"Товар {i}, синтетическая строка для проверки памяти", i % 100, 999.99])
        book.save(path)
        baseline = process.memory_info().rss
        peak[0] = baseline
        thread = threading.Thread(target=sample, daemon=True)
        thread.start()
        started = time.monotonic()
        count = sum(1 for _ in chunks(parse(path, settings), settings.chunk_size, settings.chunk_overlap))
        stop.set()
        thread.join()
        result = {
            "rows": args.rows,
            "chunks": count,
            "xlsx_bytes": path.stat().st_size,
            "seconds": round(time.monotonic() - started, 3),
            "baseline_rss_mib": round(baseline / 1024**2, 2),
            "peak_rss_mib": round(peak[0] / 1024**2, 2),
            "platform": os.name,
            "scope": "Synthetic XLSX parsing + chunking; excludes embeddings/Qdrant/Docker",
        }
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()

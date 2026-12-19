"""在临时库测量 1 万篇论文的列表性能。运行 python -m tools.benchmark_library。"""

import os
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from db.database import Database
from ui.main_window import MainWindow


def populate(db, count):
    with db.connection() as conn:
        conn.executemany(
            "INSERT INTO papers(id,title,authors,year,venue,doi,abstract) VALUES (?,?,?,?,?,?,?)",
            (
                (
                    i, f"Study {i}: local " + ("network monitoring" if i % 4 == 0 else "data management"),
                    "Zhao, San; 王 五; Liu, Song", 2000 + i % 25, "Test Letters",
                    f"10.1234/xyz{i}", "long abstract " * 75,
                )
                for i in range(1, count + 1)
            ),
        )
        conn.executemany(
            "INSERT INTO pdf_files(id,path,filename,sha256,size,mtime) VALUES (?,?,?,?,?,?)",
            ((i, f"sub/{i}.pdf", f"{i}.pdf", f"{i:064d}", 4096, 1) for i in range(1, count + 1)),
        )
        conn.execute("INSERT INTO paper_files SELECT id,id FROM papers")
        conn.execute("INSERT INTO tags(name) VALUES ('Demo')")
        conn.execute("INSERT INTO paper_tags SELECT id,1 FROM papers WHERE id % 2=0")


def measure(label, operation):
    samples = []
    for _ in range(6):
        start = perf_counter()
        operation()
        samples.append((perf_counter() - start) * 1000)
    print(f"{label}   首轮 {samples[0]:.2f} ms   后五轮中位数 {median(samples[1:]):.2f} ms", flush=True)


def main():
    app = QApplication([])
    count = 10_000
    with TemporaryDirectory() as folder, patch.object(MainWindow, "_load_theme_setting"):
        db = Database(str(Path(folder) / "sample.db"))
        populate(db, count)
        window = MainWindow(db, db.db_path)
        app.processEvents()

        def search():
            for term in ("n", "ne", "net", "netw", "netwo", "networ", "network"):
                window.search_edit.setText(term)
            assert window.paper_model.rowCount() == count // 4
            window.search_edit.clear()
            assert window.paper_model.rowCount() == count

        def filters():
            window.year_filter.setCurrentText("2001")
            window.tag_filter.setCurrentText("Demo")
            assert window.paper_model.rowCount() == count // 50
            window.year_filter.setCurrentIndex(0)
            window.tag_filter.setCurrentIndex(0)

        print(f"{count} 篇模拟题录，计时包含同步模型更新，不含屏幕绘制。")
        measure("查询论文", db.get_all_papers)
        measure("刷新列表", window.refresh_table)
        measure("连续搜索及清空（8 次）", search)
        measure("年份和标签切换（4 次）", filters)
        window.close()


if __name__ == "__main__":
    main()

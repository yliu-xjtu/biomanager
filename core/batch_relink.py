"""按完整文件指纹找回移动或改名的 PDF。预览和确认都不移动附件原件。"""
import os
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

from core.attachments import (
    MissingAttachment,
    RelinkPlan,
    _file_state,
    _missing_reason,
    _prepare,
    _registered_files,
    _update_pdf_path,
)
from core.i18n import tr
from core.scanner import compute_sha256
from db.maintenance import (
    library_file,
    maintenance_transaction,
    read_snapshot,
    safety_backup,
)


@dataclass(frozen=True)
class BatchRow:
    item: MissingAttachment
    plan: RelinkPlan | None
    reason: str


@dataclass(frozen=True)
class BatchPreview:
    rows: tuple[BatchRow, ...]
    scanned: int = 0
    warnings: tuple[str, ...] = ()


def _check_cancelled(cancelled):
    if cancelled():
        raise InterruptedError(tr("已取消批量查找或重新定位。", "Batch search or relink canceled."))


def _fingerprint(item):
    if (item.kind == "paper" and item.file_id is not None and isinstance(item.sha256, str)
            and re.fullmatch(r"[0-9a-fA-F]{64}", item.sha256)):
        return item.sha256.lower()
    return None


def _unsupported(item):
    reason = tr("证书请手动重新定位", "Relink certificates manually") if item.kind != "paper" else tr("缺少完整的文件指纹", "Incomplete fingerprint")
    return BatchRow(item, None, reason)


def _linked_directory(path):
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def _scan(directory, wanted, cancelled, progress):
    """每条路径只读一次。同指纹的多份副本、硬链接都不能擅自选取其一。"""
    root = Path(directory).absolute()
    if not root.is_dir():
        raise ValueError(tr("请选择可读取的文件夹。", "Select a readable folder."))
    real_root = root.resolve(strict=True)
    warnings = []
    files = []
    progress(0, 0, tr("正在查找 PDF…", "Searching for PDFs…"))
    for folder, dirs, names in os.walk(root, onerror=lambda exc: warnings.append(str(exc))):
        _check_cancelled(cancelled)
        parent = Path(folder)
        dirs[:] = [d for d in dirs if not _linked_directory(parent / d)]
        files.extend(parent / name for name in names if name.lower().endswith(".pdf"))

    matches = defaultdict(list)
    scanned = 0
    for number, path in enumerate(files, 1):
        _check_cancelled(cancelled)
        progress(number, len(files), str(path))
        _check_cancelled(cancelled)
        try:
            if path.is_symlink() or not path.is_file() or not path.resolve(strict=True).is_relative_to(real_root):
                continue
            state = _file_state(path)
            digest = compute_sha256(path)
            if state != _file_state(path):
                warnings.append(tr(f"读取期间文件已变更：{path}", f"The file changed while being read · {path}"))
                continue
            scanned += 1
            if digest in wanted:
                matches[digest].append((path, state))
        except OSError as exc:
            warnings.append(f"{path}：{exc}")
    _check_cancelled(cancelled)
    return matches, scanned, tuple(warnings)


def _indexes(conn, root, wanted, cancelled):
    # 每个阶段只走一遍各类别的已用路径。用文件标识识别符号链接和硬链接。
    occupied = {(stat.st_dev, stat.st_ino) for _, _, stat in
                _registered_files(conn, root, cancelled=cancelled)}
    # 即使界面只筛选了部分记录，也不能把多个失效路径指向同一个目标。
    counts = Counter()
    for path, digest in conn.execute("""
        SELECT path, lower(sha256) FROM pdf_files f
        WHERE EXISTS (SELECT 1 FROM paper_files pf WHERE pf.pdf_file_id = f.id)
    """):
        _check_cancelled(cancelled)
        if digest in wanted and _missing_reason(root, path):
            counts[digest] += 1
    return occupied, counts


def _preview_row(conn, db, item, matches, occupied, counts):
    digest = _fingerprint(item)
    if not digest:
        return _unsupported(item)
    if counts[digest] > 1:
        return BatchRow(item, None, tr("多个失效路径的指纹相同，请单独核对", "Several missing paths share this fingerprint. Review individually"))
    candidates = matches.get(digest, ())
    if not candidates:
        return BatchRow(item, None, tr("未找到相同内容的 PDF", "No matching PDF found"))
    if len(candidates) > 1:
        return BatchRow(
            item,
            None,
            tr(
                f"找到 {len(candidates)} 份相同内容的 PDF，请单独核对",
                f"Found {len(candidates)} identical PDFs. Review individually",
            ),
        )
    path, state = candidates[0]
    try:
        plan = _prepare(conn, db, item, path, occupied=occupied, verified=(state, digest))
    except (OSError, ValueError) as exc:
        return BatchRow(item, None, str(exc))
    return BatchRow(item, plan, tr("指纹一致，唯一匹配", "Unique fingerprint match"))


def preview_batch_relink(db, items, directory, *, cancelled=lambda: False,
                         progress=lambda done, total, path: None) -> BatchPreview:
    """对共享附件只生成一项计划，计划中保留全部受影响论文的编号。"""
    library = library_file(db)
    unique = {}
    for item in items:
        _check_cancelled(cancelled)
        if item.library != library:
            raise ValueError(tr("文献库已切换，请重新检查。", "The library changed. Check again."))
        key = (item.kind, item.file_id if item.file_id is not None else item.record_id)
        unique.setdefault(key, item)

    wanted = {digest for item in unique.values() if (digest := _fingerprint(item))}
    if not wanted:
        return BatchPreview(tuple(_unsupported(item) for item in unique.values()))

    matches, scanned, warnings = _scan(directory, wanted, cancelled, progress)
    progress(0, 0, tr("正在核对文献库中的附件关联…", "Checking attachment links…"))
    rows = []
    with read_snapshot(db) as conn:
        occupied, counts = _indexes(conn, library.path.parent, wanted, cancelled)
        for item in unique.values():
            _check_cancelled(cancelled)
            rows.append(_preview_row(conn, db, item, matches, occupied, counts))
    _check_cancelled(cancelled)
    if library_file(db) != library:
        raise ValueError(tr("文献库已切换，请重新检查。", "The library changed. Check again."))
    return BatchPreview(tuple(rows), scanned, warnings)


def apply_batch_relink(db, plans, *, cancelled=lambda: False,
                       progress=lambda done, total, path: None) -> Path:
    """重新计算选中 PDF 的指纹，再在同一事务内复核库、备份和写入。"""
    plans = tuple(plans)
    if not plans:
        raise ValueError(tr("请先选择待重新定位的 PDF。", "Select PDFs to relink."))
    library = library_file(db)
    checked = {}
    # 不在读取整批 PDF 期间占用数据库写锁，也不信任界面传回的指纹。
    for number, plan in enumerate(plans, 1):
        _check_cancelled(cancelled)
        if plan.item.library != library:
            raise ValueError(tr("文献库已切换，请重新检查。", "The library changed. Check again."))
        digest = _fingerprint(plan.item)
        if not digest or not plan.match or plan.merge_file_id is not None or digest in checked:
            raise ValueError(tr("批量重新定位只接受指纹一致且唯一的论文 PDF。", "Batch relinking requires unique fingerprint matches for paper PDFs."))
        target = Path(plan.new_path)
        progress(number, len(plans), str(target))
        if target.is_symlink() or not target.is_file() or _file_state(target) != plan.file_state:
            raise ValueError(tr(f"目标文件已变更，请重新查找：{target}", f"The destination file changed. Search again.\n{target}"))
        actual = compute_sha256(target)
        if actual != digest or _file_state(target) != plan.file_state:
            raise ValueError(tr(f"目标文件已变更，请重新查找：{target}", f"The destination file changed. Search again.\n{target}"))
        checked[digest] = (plan.file_state, actual)

    _check_cancelled(cancelled)
    progress(0, 0, tr("正在核对原记录及关联…", "Checking original records and links…"))
    root = library.path.parent
    with maintenance_transaction(db) as conn:
        occupied, counts = _indexes(conn, root, checked, cancelled)
        for plan in plans:
            _check_cancelled(cancelled)
            digest = _fingerprint(plan.item)
            if counts[digest] != 1:
                raise ValueError(tr("失效附件或同指纹关联已变化，请重新检查。", "The missing attachment or matching links changed. Check again."))
            current = _prepare(conn, db, plan.item, plan.new_path,
                               occupied=occupied, verified=checked[digest])
            if current != plan:
                raise ValueError(tr("条目、关联关系或所选文件已变更，请重新检查。", "The record, link or selected file changed. Check again."))
        progress(0, 0, tr("正在备份数据库…", "Backing up the database…"))
        _check_cancelled(cancelled)
        backup = safety_backup(db, "relink")
        for plan in plans:
            _check_cancelled(cancelled)
            if not _missing_reason(root, plan.item.path) or _file_state(Path(plan.new_path)) != plan.file_state:
                raise ValueError(tr("备份期间附件发生变化，已停止重新定位。", "An attachment changed during backup. Relinking stopped."))
            _update_pdf_path(conn, plan)
        _check_cancelled(cancelled)
    return backup

"""按批次固定导入偏好。服务授权绑定到具体目标，每份文档每类请求至多一次。"""
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path

from core.doi import valid_doi
from core.metadata import clean_fields, empty
from core.model_review import LIMIT, configuration
from core.ocr import cloud_config_error, get_cloud_config, safe_test_failure
from core.paths import attachment_path
from core.settings import read_preferences
from db.maintenance import LibraryFile, library_file, maintenance_transaction, safety_backup


def target_id(url):
    # 偏好中不额外存储可能带认证查询参数的 URL。
    return sha256(url.strip().encode()).hexdigest() if isinstance(url, str) and url.strip() else ""


@dataclass(frozen=True)
class Pending:
    kind: str
    record: dict
    path: str
    digest: str
    reasons: tuple
    offers: dict
    library: LibraryFile | None = None


@dataclass(frozen=True)
class ImportOptions:
    enabled: bool = True
    ocr: tuple = field(default=(), repr=False)
    model: dict | None = field(default=None, repr=False)
    index: bool = False

    @classmethod
    def load(cls):
        settings = read_preferences()
        prefs = settings.get("smart_import")
        if not isinstance(prefs, dict):
            return cls()
        if prefs.get("enabled", True) is not True:
            return cls(enabled=False)
        model = configuration(settings)
        if not model or target_id(model["api_url"]) != prefs.get("model"):
            model = None
        ocr = ()
        engines = settings.get("ocr_engines")
        if prefs.get("ocr") and isinstance(engines, dict) and engines.get("mode") == "cloud":
            config = get_cloud_config()
            if (target_id(config[0]) == prefs["ocr"] and not cloud_config_error(*config)):
                ocr = config
        return cls(ocr=ocr, model=model, index=prefs.get("index") is True)


class ImportSession:
    def __init__(self, db, root=None, *, cancelled=lambda: False, status=lambda msg: None):
        self.library = library_file(db)
        self.root = Path(root).resolve() if root else None
        self.options = ImportOptions.load()
        self.cancelled, self.status = cancelled, status
        self.corrected = 0
        self.pending = []
        self.calls = {"PaddleOCR": 0, "大模型": 0, "DOI 补查": 0}

    def summary(self):
        if not self.options.enabled:
            return ""
        counts = [f"{name} {count} 次" for name, count in self.calls.items() if count]
        text = f"自动纠正 {self.corrected} 项，待核对 {len(self.pending)} 项"
        return text + ("  ·  " + "，".join(counts) if counts else "")


class ChangedFile(ValueError):
    pass


class DetectedCertificate(Exception):
    """首页证据比文件名更可靠。中断论文流程，保留已完成的 OCR。"""

    def __init__(self, kind, digest, text=None):
        super().__init__("识别到证书，切换到证书导入")
        self.kind, self.digest, self.text = kind, digest, text


def check_paper_page(text, digest, *, online=False):
    from core.extractor import is_patent_certificate, is_software_certificate
    if is_patent_certificate(text or ""):
        raise DetectedCertificate("patent", digest, text if online else None)
    if is_software_certificate(text or ""):
        raise DetectedCertificate("software", digest, text if online else None)


class Services:
    def __init__(self, session, kind, path, digest, *, prior_ocr=None):
        self.session, self.kind = session, kind
        self.path, self.digest = str(path), digest
        self.reasons, self.offers = [], {}
        self.failures = []
        self.changes, self.issues = {}, {}
        self.solo_verified = False
        self._ocr, self._model = prior_ocr, None
        self._index = None
        self.doi, self.title = None, None
        self._remote = (not Path(path).is_symlink()
                        and (not session.root or Path(path).resolve().is_relative_to(session.root)))

    @property
    def can_ocr(self):
        return self._remote and bool(self.session.options.ocr) and not self.session.cancelled()

    @property
    def can_model(self):
        return self._remote and bool(self.session.options.model) and not self.session.cancelled()

    def problem(self, message):
        if message and message not in self.reasons:
            self.reasons.append(message)

    def offer(self, key, value):
        if not empty(value):
            self.offers.setdefault(key, value)

    def check(self, db=None):
        from core.scanner import compute_sha256
        try:
            if db is not None and library_file(db) != self.session.library:
                raise ChangedFile("文献库已变更，请重新导入。")
            if not self.digest or compute_sha256(self.path) != self.digest:
                raise ChangedFile("文件在识别期间已变更，请重新导入。")
        except OSError as exc:
            raise ChangedFile("文件在识别期间已移走，请重新导入。") from exc

    def _start(self, source):
        self.check()
        self.session.calls[source] += 1
        self.session.status(f"智能识别 · {source} · {Path(self.path).name}")

    def ocr(self):
        from core.ocr import ocr_pdf_page

        if self._ocr is None and self.can_ocr:
            self._ocr = ""
            self._start("PaddleOCR")
            try:
                text = ocr_pdf_page(self.path, cloud_config=self.session.options.ocr)
                if text and not text.startswith("[OCR "):
                    self._ocr = text
                else:
                    self.failures.append("PaddleOCR：" + safe_test_failure(text))
            except Exception:  # noqa: BLE001 - 服务错误不能泄露请求数据，也不能阻止本机导入。
                self.failures.append("PaddleOCR 暂不可用，保留本机结果")
        if self.kind == "paper" and self._ocr:
            check_paper_page(self._ocr, self.digest, online=True)
        return self._ocr or ""

    def model(self, text):
        from core.model_review import model_fields
        from core.patent_model import patent_model_fields

        if self._model is None and self.can_model and text and text.strip():
            self._model = {}
            self._start("大模型")
            try:
                parse = model_fields if self.kind == "paper" else patent_model_fields
                self._model = parse(text[:LIMIT], self.session.options.model) or {}
                if not self._model:
                    self.failures.append("大模型未返回可由原文验证的字段")
            except Exception:  # noqa: BLE001 - 不回显异常正文。
                self.failures.append("大模型暂不可用，保留本机结果")
        return self._model or {}

    def set_index(self, meta, resolved):
        # 原扫描流程已检索过的索引只复用，不再次查询。OCR 中的 DOI 和文件名不可作为查询依据。
        if meta.get("local_ocr") or meta.get("doi_uncertain") or "doi" in (meta.get("ocr_fields") or ()):
            self._index = {}
            return
        self.doi = valid_doi(meta.get("doi"))
        self.title = meta.get("title")
        if resolved is not None:
            self._index = resolved

    def index(self):
        from core.online_review import suggest_online
        from core.resolver import _useful_title

        if self._index is not None:
            return self._index
        self._index = {}
        if (not self._remote or not self.session.options.index or not self.doi
                or self.session.cancelled() or not _useful_title(self.title)):
            return {}
        self._start("DOI 补查")
        try:
            found = suggest_online(None, {"doi": self.doi, "title": self.title}, include_matches=True)
            if _useful_title(found.values.get("title")) == _useful_title(self.title):
                self._index = found.values
                if getattr(found, "disputed", ()):
                    self.problem("公开题录存在分歧")
        except Exception:  # noqa: BLE001 - 额外检索失败时保留本机证据。
            self.failures.append("DOI 补查失败")
        return self._index

    def finish(self, record, path, changes, issues):
        if not record:
            return
        if changes:
            self.session.corrected += 1
        for message in issues.values():
            self.problem(message)
        offers = {k: v for k, v in self.offers.items() if str(record.get(k)) != str(v) and k not in changes}
        if self.reasons or offers:
            self.session.pending.append(Pending(self.kind, record, path, self.digest, tuple(self.reasons + self.failures),
                                                offers, self.session.library))


def apply_pending(db, selected):
    """一次确认对应一次备份和事务。只接收本批精确匹配的字段和原件。"""
    from core.attachments import _file_state
    from core.scanner import compute_sha256
    from core.smart_review import issues

    library = library_file(db)
    if not selected:
        raise ValueError("请选择需要采用的字段。")
    checks = {}
    for item, values in selected:
        key = item.kind, item.record["id"]
        allowed = ("title", "authors", "year", "venue") if item.kind == "paper" else ("inventors",)
        if (item.kind not in ("paper", "patent") or item.library != library or key in checks
                or not values or not values.items() <= item.offers.items() or not values.keys() <= set(allowed)
                or (item.kind == "paper" and clean_fields(values, allowed) != values)):
            raise ValueError("所选字段或文献库已变化，请重新核对。")
        path = attachment_path(library.path.parent, item.path)
        if not path or not path.is_file():
            raise ValueError("原件已移走，未写入。")
        state = _file_state(path)
        if not item.digest or compute_sha256(path) != item.digest:
            raise ValueError("原件在导入后已变化，未写入。")
        checks[key] = (path, state)

    with maintenance_transaction(db) as conn:
        if library_file(db) != library:
            raise ValueError("文献库已切换，请重新核对。")
        for item, values in selected:
            pid = item.record["id"]
            if item.kind == "paper":
                row = conn.execute("SELECT * FROM papers WHERE id=?", (pid,)).fetchone()
                links = conn.execute("""
                    SELECT pf.paper_id FROM pdf_files f JOIN paper_files pf ON f.id=pf.pdf_file_id
                    WHERE f.path=? AND f.sha256=?""", (item.path, item.digest)).fetchall()
                if [r[0] for r in links] != [pid]:
                    raise ValueError("PDF 关联已变化，请重新核对。")
            else:
                row = conn.execute("SELECT * FROM patents WHERE id=? AND file_path=?", (pid, item.path)).fetchone()
            if not row or dict(row) != item.record:
                raise ValueError("记录在导入后已变化，请重新核对。")
        backup = safety_backup(db, "import_review")
        for item, values in selected:
            pid = item.record["id"]
            if item.kind == "paper":
                db.update_paper(pid, connection=conn, **values)
                if not issues({**item.record, **values}):
                    conn.execute("""UPDATE pdf_files SET parse_status='success' WHERE path=? AND sha256=?
                                    AND COALESCE(parse_error,'')='' AND parse_status IN ('needs_review','needs_ocr')""",
                                 (item.path, item.digest))
            else:
                db.update_patent(pid, connection=conn, **values)
        if any(_file_state(path) != state for path, state in checks.values()):
            raise ValueError("写入期间原件已变更，已撤回本批修改。")
    return backup

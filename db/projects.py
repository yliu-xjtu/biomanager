"""可选的项目台账。项目按标签名关联成果，不增删已有成果或标签。"""
import json
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import date
from pathlib import PurePosixPath, PureWindowsPath
from uuid import uuid4

from core.sync_paths import PREFIX, decode_paths, encode_paths
from db.maintenance import library_file, maintenance_transaction, read_snapshot


@dataclass(frozen=True)
class Project:
    id: str = ""
    name: str = ""
    number: str = ""
    tag: str = ""
    folder: str = ""
    notes: str = ""
    archived: bool = False
    short_name: str = ""
    extra_folders: tuple[str, ...] = ()

    @property
    def display_name(self) -> str:
        return self.short_name or self.name

    @property
    def folders(self) -> tuple[str, ...]:
        return ((self.folder,) if self.folder else ()) + self.extra_folders


@dataclass(frozen=True)
class Task:
    id: str = ""
    project_id: str = ""
    title: str = ""
    due: str = ""
    owner: str = ""
    notes: str = ""
    completed: str = ""


_TABLES = {Project: "research_projects", Task: "project_tasks"}
_SCHEMA = {
    "research_projects": """CREATE TABLE research_projects (
        id TEXT PRIMARY KEY NOT NULL,
        name TEXT NOT NULL UNIQUE,
        number TEXT NOT NULL,
        tag TEXT UNIQUE,
        folder TEXT NOT NULL,
        notes TEXT NOT NULL,
        archived INTEGER NOT NULL CHECK (archived IN (0, 1))
    )""",
    "project_tasks": """CREATE TABLE project_tasks (
        id TEXT PRIMARY KEY NOT NULL,
        project_id TEXT NOT NULL REFERENCES research_projects(id),
        title TEXT NOT NULL,
        due TEXT NOT NULL,
        owner TEXT NOT NULL,
        notes TEXT NOT NULL,
        completed TEXT NOT NULL
    )""",
}
# Keep the two original tables intact. Each optional table is created on first use.
_SHORT_NAMES = """CREATE TABLE project_short_names (
    project_id TEXT PRIMARY KEY NOT NULL REFERENCES research_projects(id),
    short_name TEXT NOT NULL
)"""
_EXTRA_FOLDERS = """CREATE TABLE project_extra_folders (
    project_id TEXT PRIMARY KEY NOT NULL REFERENCES research_projects(id),
    folders TEXT NOT NULL
)"""
_ALL_TABLES = {**_SCHEMA, "project_short_names": _SHORT_NAMES, "project_extra_folders": _EXTRA_FOLDERS}
_STALE = "记录已变更或删除，请刷新项目台账后重试。"


def _schema_version(conn):
    # First use of optional tables must not invalidate other open editors.
    version = conn.execute("PRAGMA schema_version").fetchone()[0]
    optional = conn.execute("""SELECT count(*) FROM sqlite_master WHERE type='table'
        AND name IN ('advanced_data', 'project_short_names', 'project_extra_folders', 'folder_profiles')""")
    return version - optional.fetchone()[0]


def _tables(conn):
    tables = dict(conn.execute("""SELECT name, sql FROM sqlite_master
        WHERE lower(name) IN ('research_projects', 'project_tasks', 'project_short_names', 'project_extra_folders')"""))
    if tables and not (_SCHEMA.items() <= tables.items() <= _ALL_TABLES.items()):
        raise ValueError("项目台账结构不兼容，请检查文献库版本。")
    return tables


def _select_projects(tables):
    fields = "p.*"
    source = "research_projects p"
    if "project_short_names" in tables:
        fields += ", COALESCE(s.short_name, '') AS short_name"
        source += " LEFT JOIN project_short_names s ON p.id = s.project_id"
    if "project_extra_folders" in tables:
        fields += ", f.folders AS folders_json"
        source += " LEFT JOIN project_extra_folders f ON p.id = f.project_id"
    return f"SELECT {fields} FROM {source}"


def _clean(text, *, multiline=False):
    if not isinstance(text, str) or "\0" in text or (not multiline and ("\n" in text or "\r" in text)):
        raise ValueError("请检查输入的文本格式。")
    return text.strip()


def _day(value):
    value = _clean(value)
    if value:
        try:
            if date.fromisoformat(value).isoformat() != value:
                raise ValueError
        except ValueError:
            raise ValueError("请输入有效日期，格式为 YYYY-MM-DD。") from None
    return value


def _project(new):
    name, tag = _clean(new.name), _clean(new.tag)
    if not name:
        raise ValueError("请填写项目名称。")
    if ";" in tag or "；" in tag or not new.tag.isprintable():
        raise ValueError("标签不能包含分号或特殊字符。")
    if not isinstance(new.folder, str) or not isinstance(new.extra_folders, tuple) or "" in new.extra_folders:
        raise ValueError("请选择项目文件夹的完整路径。")
    seen = set()
    for folder in new.folders:
        if not isinstance(folder, str) or "\0" in folder:
            raise ValueError("请选择项目文件夹的完整路径。")
        path = PurePosixPath(folder) if folder.startswith("/") else PureWindowsPath(folder)
        if not path.is_absolute():
            raise ValueError("请选择项目文件夹的完整路径。")
        if path in seen:
            raise ValueError("该目录已关联到当前项目。")
        seen.add(path)
    if type(new.archived) is not bool:
        raise ValueError("项目归档状态无效。")
    return replace(new, name=name, short_name=_clean(new.short_name), tag=tag,
                   number=_clean(new.number), notes=_clean(new.notes, multiline=True))


def _task(new):
    title = _clean(new.title)
    if not title:
        raise ValueError("请填写任务名称。")
    due = _day(new.due)
    if due == date.max.isoformat():
        raise ValueError("请选择早于 9999-12-31 的截止日期，以便导出全天日历。")
    return replace(new, title=title, owner=_clean(new.owner), due=due,
                   completed=_day(new.completed), notes=_clean(new.notes, multiline=True))


def _record(kind, row, library):
    values = dict(row)
    if kind is Project:
        raw = values.pop("folders_json", None)
        if raw is not None:
            try:
                folders = json.loads(raw)
                if not isinstance(folders, list) or not all(isinstance(f, str) for f in folders):
                    raise ValueError
            except (ValueError, TypeError, RecursionError) as exc:
                raise ValueError("项目台账记录格式有误，请检查文献库。") from exc
            values["extra_folders"] = tuple(folders)
        paths = (values["folder"], *values.get("extra_folders", ()))
        if any(isinstance(path, str) and path.startswith(PREFIX) for path in paths):
            values = decode_paths({"projects": [values]}, library.path.parent)["projects"][0]
        if values["archived"] not in (0, 1):
            raise ValueError("项目归档状态无效。")
        values["archived"] = bool(values["archived"])
        if values["tag"] is None:
            values["tag"] = ""
    record = kind(**values)
    check = _project if kind is Project else _task
    if not _clean(record.id) or check(record) != record:
        raise ValueError("项目台账记录格式有误，请检查文献库。")
    return record


def _check_original(conn, original, library, tables):
    select = _select_projects(tables) if isinstance(original, Project) else "SELECT * FROM project_tasks"
    row = conn.execute(select + " WHERE id = ?", (original.id,)).fetchone()
    if not row or _record(type(original), row, library) != original:
        raise ValueError(_STALE)
    return row


def _project_values(new, original, row, root):
    values = asdict(new)
    try:
        values = encode_paths({"projects": [values]}, root)["projects"][0]
    except ValueError:
        # A share may have no portable library root. Keep its absolute paths.
        pass
    if original is not None:
        # Moving the database next to a previously external folder must not turn
        # that link into a library-relative one when editing unrelated fields.
        if new.folder == original.folder:
            values["folder"] = row["folder"]
        if original.extra_folders:
            # The optimistic check above already validated this JSON array.
            saved = dict(zip(original.extra_folders, json.loads(row["folders_json"]), strict=True))
            values["extra_folders"] = tuple(
                saved.get(path, encoded) for path, encoded in zip(new.extra_folders, values["extra_folders"], strict=True)
            )
    return values


def _active_project(conn, project_id):
    project = conn.execute("SELECT archived FROM research_projects WHERE id = ?", (project_id,)).fetchone()
    if not project:
        raise ValueError("请选择当前文献库中的项目。")
    if project["archived"]:
        raise ValueError("项目已归档，请先恢复项目再修改任务。")


def _insert(conn, table, rows):
    if rows:
        fields = ", ".join(rows[0])
        args = ", ".join(f":{k}" for k in rows[0])
        conn.executemany(f"INSERT INTO {table} ({fields}) VALUES ({args})", rows)


class ProjectStore:
    def __init__(self, db):
        self.db = db
        self.library = library_file(db)
        self._restore_count = getattr(db, "_restore_count", 0)
        with read_snapshot(db) as conn:
            self._version = _schema_version(conn)
            self._check_library(conn)

    def _check_library(self, conn):
        if (self.library != library_file(self.db) or self._version != _schema_version(conn)
                or self._restore_count != getattr(self.db, "_restore_count", 0)):
            raise ValueError("文献库已切换或更新，请刷新项目台账后重试。")

    def snapshot(self) -> tuple[list[Project], list[Task]]:
        with read_snapshot(self.db) as conn:
            self._check_library(conn)
            tables = _tables(conn)
            if not tables:
                return [], []
            projects = [_record(Project, r, self.library)
                        for r in conn.execute(_select_projects(tables) + " ORDER BY p.rowid")]
            tasks = [_record(Task, r, self.library) for r in conn.execute("SELECT * FROM project_tasks ORDER BY rowid")]
            ids = {p.id for p in projects}
            if any(task.project_id not in ids for task in tasks):
                raise ValueError("存在未关联项目的任务，请检查文献库。")
            return projects, tasks

    @contextmanager
    def _write(self):
        if self.library != library_file(self.db):
            raise ValueError("文献库已切换，请重新打开项目台账。")
        with maintenance_transaction(self.db) as conn:
            self._check_library(conn)
            tables = _tables(conn)
            if not tables:
                # 不用 executescript，确保两张表和首次保存共同提交或回滚。
                for ddl in _SCHEMA.values():
                    conn.execute(ddl)
            yield conn, tables
            version = _schema_version(conn)
        self._version = version

    def _save(self, new, original):
        table = _TABLES[type(new)]
        if original is None:
            if new.id:
                raise ValueError(_STALE)
            new = replace(new, id=uuid4().hex)
        elif type(original) is not type(new) or new.id != original.id or not new.id:
            raise ValueError(_STALE)

        with self._write() as (conn, tables):
            row = _check_original(conn, original, self.library, tables) if original else None
            if isinstance(new, Project):
                values = _project_values(new, original, row, self.library.path.parent)
                # Return exactly the decoded snapshot used for subsequent optimistic checks.
                new = _record(Project, values, self.library)
                values.pop("short_name")
                extra_folders = values.pop("extra_folders")
                # SQLite 允许 UNIQUE 字段存在多个 NULL，即多个项目可以暂不关联标签。
                values["tag"] = new.tag or None
                same = conn.execute("""SELECT name FROM research_projects
                    WHERE id <> :id AND (name = :name OR tag = :tag)""", values).fetchone()
                if same:
                    raise ValueError("项目名称已存在。" if same["name"] == new.name else "该标签已关联其他项目。")
            else:
                values = asdict(new)
                _active_project(conn, new.project_id)
                if original and original.project_id != new.project_id:
                    _active_project(conn, original.project_id)
            if original:
                assignments = ", ".join(f"{k} = :{k}" for k in values if k != "id")
                conn.execute(f"UPDATE {table} SET {assignments} WHERE id = :id", values)
            else:
                _insert(conn, table, [values])
            if isinstance(new, Project) and new.short_name != (original.short_name if original else ""):
                if "project_short_names" not in tables:
                    conn.execute(_SHORT_NAMES)
                conn.execute("""INSERT INTO project_short_names (project_id, short_name) VALUES (?, ?)
                    ON CONFLICT (project_id) DO UPDATE SET short_name = excluded.short_name""",
                    (new.id, new.short_name))
            if isinstance(new, Project) and new.extra_folders != (original.extra_folders if original else ()):
                if "project_extra_folders" not in tables:
                    conn.execute(_EXTRA_FOLDERS)
                conn.execute("""INSERT INTO project_extra_folders (project_id, folders) VALUES (?, ?)
                    ON CONFLICT (project_id) DO UPDATE SET folders = excluded.folders""",
                    (new.id, json.dumps(extra_folders, ensure_ascii=False)))
        return new

    def save_project(self, new: Project, original: Project | None = None) -> Project:
        return self._save(_project(new), original)

    def save_task(self, new: Task, original: Task | None = None) -> Task:
        return self._save(_task(new), original)

    def add_tasks(self, project: Project, tasks: list[Task]) -> list[Task]:
        """按项目一次录入多条待办，保留已有待办和批次内首次出现的记录。"""
        pending = []
        for task in tasks:
            if task.id != "" or task.completed != "" or task.project_id != project.id:
                raise ValueError("只能批量添加当前项目下尚未保存、未完成的任务。")
            pending.append(_task(task))
        added = []
        with self._write() as (conn, tables):
            _check_original(conn, project, self.library, tables)
            _active_project(conn, project.id)
            # 取得写锁后再核对现有待办，避免与另一窗口同时粘贴产生重复项。
            known = {tuple(row) for row in conn.execute(
                "SELECT title, owner, due FROM project_tasks WHERE project_id = ? AND completed = ''",
                (project.id,))}
            for task in pending:
                key = task.title, task.owner, task.due
                if key not in known:
                    known.add(key)
                    added.append(replace(task, id=uuid4().hex))
            _insert(conn, _TABLES[Task], [asdict(t) for t in added])
        return added

    def remove_task(self, original: Task):
        with self._write() as (conn, tables):
            _check_original(conn, original, self.library, tables)
            _active_project(conn, original.project_id)
            # 不允许用户自定义表通过级联删除丢失数据。
            if conn.execute("""SELECT 1 FROM sqlite_master m, pragma_foreign_key_list(m.name) f
                WHERE m.type = 'table' AND lower(f."table") = 'project_tasks' LIMIT 1""").fetchone():
                raise ValueError("任务存在自定义关联，无法安全移除。")
            conn.execute("DELETE FROM project_tasks WHERE id = ?", (original.id,))

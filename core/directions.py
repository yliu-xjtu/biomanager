"""研究方向、学生目标和进度随文献库存储，独立模式兼容原有 JSON。"""
from dataclasses import asdict, dataclass, replace
from uuid import uuid4

from PySide6.QtCore import QLockFile

from core import settings
from core.i18n import tr

_KEY = "research_directions.json"


@dataclass(frozen=True)
class Student:
    id: str
    name: str
    goal: str = ""
    progress: str = ""
    degree: str = ""
    archived: bool = False


@dataclass(frozen=True)
class Direction:
    id: str
    name: str
    students: tuple[Student, ...] = ()


def _text(value):
    if not isinstance(value, str) or "\0" in value:
        raise ValueError(tr("请输入有效的文字。", "Enter valid text."))
    return value


def _name(value):
    if not _text(value).strip() or "\n" in value or "\r" in value:
        raise ValueError(tr("方向名称和学生姓名不能为空或包含换行。", "Enter a non-empty name on a single line."))
    return value.strip()


def _degree(value):
    if value not in ("", "master", "phd", "undergrad"):
        raise ValueError(tr("请选择本科（大四）、硕士、博士或未填。",
                            "Choose a final-year undergraduate, Master’s, PhD or Unset."))
    return value


def _archived(value):
    if type(value) is not bool:
        raise ValueError(tr("学生归档状态无效。", "Invalid student archive status."))
    return value


def parse_directions(data) -> tuple[Direction, ...]:
    """与备份校验共用。旧记录默认在读，未指定培养层次时留空。"""
    if not isinstance(data, dict) or set(data) != {"directions"} or not isinstance(data["directions"], list):
        raise ValueError
    directions = []
    ids, names, student_ids = set(), set(), set()
    for row in data["directions"]:
        if not isinstance(row, dict) or set(row) != {"id", "name", "students"} or not isinstance(row["students"], list):
            raise ValueError
        key, name = _name(row["id"]), _name(row["name"])
        if key in ids or name in names:
            raise ValueError
        ids.add(key)
        names.add(name)
        students = []
        for item in row["students"]:
            if not isinstance(item, dict) or set(item) - {"degree", "archived"} != {"id", "name", "goal", "progress"}:
                raise ValueError
            student_id = _name(item["id"])
            if student_id in student_ids:
                raise ValueError
            student_ids.add(student_id)
            students.append(Student(
                student_id, _name(item["name"]), _text(item["goal"]), _text(item["progress"]),
                _degree(item.get("degree", "")), _archived(item.get("archived", False))
            ))
        directions.append(Direction(key, name, tuple(students)))
    return tuple(directions)


def _record(direction):
    data = asdict(direction)
    # 文献库会在序列化前校验 JSON 结构，学生列表不能保留为元组。
    data["students"] = list(data["students"])
    # 可选字段未使用时保持旧版格式。
    for student in data["students"]:
        if not student["degree"]:
            del student["degree"]
        if not student["archived"]:
            del student["archived"]
    return data


def _shift(items, index, offset, *, visible=None):
    if type(offset) is not int or offset not in (-1, 1):
        raise ValueError(tr("每次只能上移或下移一行。", "Move one row up or down at a time."))
    target = index + offset
    while 0 <= target < len(items) and visible and not visible(items[target]):
        target += offset
    if not 0 <= target < len(items):
        return items
    rows = list(items)
    rows[index], rows[target] = rows[target], rows[index]
    return tuple(rows)


class DirectionStore:
    def __init__(self, db=None):
        self._library = None
        if db is None:
            self._path = settings.config_dir() / _KEY
        else:
            from db.advanced import AdvancedStore
            self._library = AdvancedStore(db)
        self.reload()

    @property
    def directions(self) -> tuple[Direction, ...]:
        return self._directions

    def _read(self):
        if self._path.is_symlink():
            raise ValueError(tr("研究方向文件是符号链接，请检查配置目录。",
                                "The research groups file is a symbolic link. Check the settings folder."))
        try:
            return parse_directions(settings._read_file(self._path))
        except FileNotFoundError:
            return ()
        except (TypeError, ValueError, RecursionError) as exc:
            raise ValueError(tr("研究方向数据损坏，请检查 research_directions.json。原文件已保留。",
                                "Invalid research_directions.json. The original file was preserved.")) from exc
        except OSError as exc:
            raise OSError(tr("无法读取研究方向，请检查配置目录的访问权限。",
                             "Could not read research groups. Check the settings folder permissions.")) from exc

    def reload(self):
        if self._library is None:
            self._directions = self._read()
            return
        data = self._library.snapshot()[_KEY]
        self._directions = parse_directions(data)
        # 比较原始快照，避免旧版可选字段的缺省写法引起误报。
        self._expected = data

    def _save(self, directions):
        directions = tuple(directions)
        if directions == self._directions:
            return
        if len({d.name for d in directions}) != len(directions):
            raise ValueError(tr("该研究方向名称已存在。", "A research group with this name already exists."))
        data = {"directions": [_record(d) for d in directions]}
        if self._library is not None:
            self._library.save(_KEY, data, expected=self._expected)
            self._expected = data
            self._directions = directions
            return
        try:
            self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            lock = QLockFile(str(self._path) + ".lock")
            if not lock.tryLock(100):
                raise ValueError(tr("研究方向正在保存或目录不可写，请稍后重试。",
                                    "The file is busy or the folder is read-only. Try again later."))
            try:
                if self._read() != self._directions:
                    raise ValueError(tr("研究方向已在其他窗口修改，请刷新后重试。",
                                        "Another window changed the research groups. Refresh and try again."))
                settings._write_file(self._path, data)
                self._directions = directions
            finally:
                lock.unlock()
        except OSError as exc:
            raise OSError(tr("无法保存研究方向，请检查配置目录的权限和可用空间。",
                             "Could not save research groups. Check folder permissions and free space.")) from exc

    def _index(self, direction_id):
        for i, direction in enumerate(self._directions):
            if direction.id == direction_id:
                return i
        raise ValueError(tr("该研究方向已不存在，请刷新后重新选择。", "This group no longer exists. Refresh and select again."))

    def _locate(self, student_id):
        for i, direction in enumerate(self._directions):
            for j, student in enumerate(direction.students):
                if student.id == student_id:
                    return i, j
        raise ValueError(tr("该学生已不存在，请刷新后重新选择。", "This student no longer exists. Refresh and select again."))

    def add_direction(self, name):
        direction = Direction(uuid4().hex, _name(name))
        self._save((*self._directions, direction))
        return direction

    def rename_direction(self, id, name):
        i = self._index(id)
        rows = list(self._directions)
        rows[i] = replace(rows[i], name=_name(name))
        self._save(rows)

    def move_direction(self, id, offset):
        self._save(_shift(self._directions, self._index(id), offset))

    def remove_direction(self, id):
        i = self._index(id)
        if self._directions[i].students:
            raise ValueError(tr("该方向仍有学生，请先将学生移至其他方向或移除。",
                                "Move or remove the students in this group first."))
        self._save(self._directions[:i] + self._directions[i + 1:])

    def add_student(self, direction_id, name, degree=""):
        i = self._index(direction_id)
        student = Student(uuid4().hex, _name(name), degree=_degree(degree))
        rows = list(self._directions)
        rows[i] = replace(rows[i], students=(*rows[i].students, student))
        self._save(rows)
        return student

    def edit_student(self, student_id, field, value):
        validators = {"name": _name, "degree": _degree, "goal": _text, "progress": _text, "archived": _archived}
        if field not in validators:
            raise ValueError(tr("无法修改此学生字段。", "This student field cannot be edited."))
        i, j = self._locate(student_id)
        rows = list(self._directions)
        students = list(rows[i].students)
        students[j] = replace(students[j], **{field: validators[field](value)})
        rows[i] = replace(rows[i], students=tuple(students))
        self._save(rows)

    def reorder_student(self, student_id, offset):
        i, j = self._locate(student_id)
        rows = list(self._directions)
        students = rows[i].students
        # 只交换当前名单里可见的两人，另一份名单的位置不动。
        ordered = _shift(students, j, offset, visible=lambda other: other.archived == students[j].archived)
        rows[i] = replace(rows[i], students=ordered)
        self._save(rows)

    def _transfer(self, student_id, target):
        i, j = self._locate(student_id)
        if i == target:
            return
        rows = list(self._directions)
        students = rows[i].students
        rows[i] = replace(rows[i], students=students[:j] + students[j + 1:])
        if target is not None:
            rows[target] = replace(rows[target], students=(*rows[target].students, students[j]))
        self._save(rows)

    def move_student(self, student_id, direction_id):
        self._transfer(student_id, self._index(direction_id))

    def remove_student(self, student_id):
        self._transfer(student_id, None)

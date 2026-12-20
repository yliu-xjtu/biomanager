"""本机研究方向及学生的当前目标、进度，独立于文献库。"""
from dataclasses import asdict, dataclass, replace
from uuid import uuid4

from PySide6.QtCore import QLockFile

from core import settings


@dataclass(frozen=True)
class Student:
    id: str
    name: str
    goal: str = ""
    progress: str = ""


@dataclass(frozen=True)
class Direction:
    id: str
    name: str
    students: tuple[Student, ...] = ()


def _text(value):
    if not isinstance(value, str) or "\0" in value:
        raise ValueError("请输入有效的文字。")
    return value


def _name(value):
    if not _text(value).strip() or "\n" in value or "\r" in value:
        raise ValueError("方向名称和学生姓名不能为空或包含换行。")
    return value.strip()


class DirectionStore:
    def __init__(self):
        self._path = settings.config_dir() / "research_directions.json"
        self.reload()

    @property
    def directions(self) -> tuple[Direction, ...]:
        return self._directions

    def _read(self):
        if self._path.is_symlink():
            raise ValueError("研究方向文件是符号链接，请检查配置目录。")
        try:
            data = settings._read_file(self._path)
            if set(data) != {"directions"} or not isinstance(data["directions"], list):
                raise ValueError
            directions = []
            ids, names, student_ids = set(), set(), set()
            for row in data["directions"]:
                if set(row) != {"id", "name", "students"} or not isinstance(row["students"], list):
                    raise ValueError
                key, name = _name(row["id"]), _name(row["name"])
                if key in ids or name in names:
                    raise ValueError
                ids.add(key)
                names.add(name)
                students = []
                for item in row["students"]:
                    if set(item) != {"id", "name", "goal", "progress"}:
                        raise ValueError
                    student_id = _name(item["id"])
                    if student_id in student_ids:
                        raise ValueError
                    student_ids.add(student_id)
                    students.append(Student(
                        student_id, _name(item["name"]), _text(item["goal"]), _text(item["progress"])
                    ))
                directions.append(Direction(key, name, tuple(students)))
            return tuple(directions)
        except FileNotFoundError:
            return ()
        except (TypeError, ValueError, RecursionError) as exc:
            raise ValueError("研究方向数据损坏，请检查 research_directions.json。原文件已保留。") from exc
        except OSError as exc:
            raise OSError("无法读取研究方向，请检查配置目录的访问权限。") from exc

    def reload(self):
        self._directions = self._read()

    def _save(self, directions):
        directions = tuple(directions)
        if directions == self._directions:
            return
        if len({d.name for d in directions}) != len(directions):
            raise ValueError("该研究方向名称已存在。")
        try:
            self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            lock = QLockFile(str(self._path) + ".lock")
            if not lock.tryLock(100):
                raise ValueError("研究方向正在保存或目录不可写，请稍后重试。")
            try:
                if self._read() != self._directions:
                    raise ValueError("研究方向已在其他窗口修改，请刷新后重试。")
                settings._write_file(self._path, {"directions": [asdict(d) for d in directions]})
                self._directions = directions
            finally:
                lock.unlock()
        except OSError as exc:
            raise OSError("无法保存研究方向，请检查配置目录的权限和可用空间。") from exc

    def _index(self, direction_id):
        for i, direction in enumerate(self._directions):
            if direction.id == direction_id:
                return i
        raise ValueError("该研究方向已不存在，请刷新后重新选择。")

    def _locate(self, student_id):
        for i, direction in enumerate(self._directions):
            for j, student in enumerate(direction.students):
                if student.id == student_id:
                    return i, j
        raise ValueError("该学生已不存在，请刷新后重新选择。")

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
        if type(offset) is not int or offset not in (-1, 1):
            raise ValueError("每次只能上移或下移一个研究方向。")
        i = self._index(id)
        target = i + offset
        if 0 <= target < len(self._directions):
            rows = list(self._directions)
            rows[i], rows[target] = rows[target], rows[i]
            self._save(rows)

    def remove_direction(self, id):
        i = self._index(id)
        if self._directions[i].students:
            raise ValueError("该方向仍有学生，请先将学生移至其他方向或移除。")
        self._save(self._directions[:i] + self._directions[i + 1:])

    def add_student(self, direction_id, name):
        i = self._index(direction_id)
        student = Student(uuid4().hex, _name(name))
        rows = list(self._directions)
        rows[i] = replace(rows[i], students=(*rows[i].students, student))
        self._save(rows)
        return student

    def edit_student(self, student_id, field, value):
        if field not in ("name", "goal", "progress"):
            raise ValueError("只能修改姓名、当前目标和进度。")
        i, j = self._locate(student_id)
        rows = list(self._directions)
        students = list(rows[i].students)
        students[j] = replace(students[j], **{field: _name(value) if field == "name" else _text(value)})
        rows[i] = replace(rows[i], students=tuple(students))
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

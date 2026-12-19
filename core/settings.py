"""按用户保存 BioManager 的设置。启动目录和文献库目录不能决定从哪里加载配置。"""

import json
import logging
import os
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

logger = logging.getLogger(__name__)


def _absolute_env(key):
    value = os.environ.get(key)
    if value and Path(value).is_absolute():
        return Path(value)
    return None


def config_dir() -> Path:
    """配置按平台存放，打包自检可指定隔离目录。"""
    override = _absolute_env("BIOMANAGER_DATA_DIR")
    if override:
        return override
    home = Path.home()
    if sys.platform == "darwin":
        base = home / "Library" / "Application Support"
    elif sys.platform == "win32":
        base = _absolute_env("APPDATA") or home / "AppData" / "Roaming"
    else:
        base = _absolute_env("XDG_CONFIG_HOME") or home / ".config"
    return base / "BioManager"


def log_path() -> Path:
    override = _absolute_env("BIOMANAGER_DATA_DIR")
    home = Path.home()
    if override:
        folder = override / "logs"
    elif sys.platform == "darwin":
        folder = home / "Library" / "Logs" / "BioManager"
    elif sys.platform == "win32":
        base = _absolute_env("LOCALAPPDATA") or home / "AppData" / "Local"
        folder = base / "BioManager" / "Logs"
    else:
        base = _absolute_env("XDG_STATE_HOME") or home / ".local" / "state"
        folder = base / "BioManager"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return folder / "app.log"


def _legacy_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[1]


def _read_file(path):
    with path.open(encoding="utf-8-sig") as stream:
        data = json.load(stream)
    if not isinstance(data, dict):
        raise ValueError(f"{path} 的内容应为 JSON 对象")
    return data


def _write_file(path, data, *, migrate=False):
    """先写入同目录的私有文件。迁移只允许新增，不能覆盖其他进程刚保存的设置。"""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete=False)
    try:
        with temp:
            json.dump(data, temp, ensure_ascii=False, indent=2)
            temp.flush()
            os.fsync(temp.fileno())
        if migrate:
            os.link(temp.name, path)
        else:
            os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


def _load(name):
    path = config_dir() / name
    try:
        data = _read_file(path)
    except FileNotFoundError:
        if _absolute_env("BIOMANAGER_DATA_DIR"):
            return {}
        legacy = _legacy_dir() / name
        if legacy.is_symlink() or not legacy.is_file():
            return {}
        data = _read_file(legacy)
        if name == "app_config.json":
            old = data.get("last_db_path")
            if isinstance(old, str) and old and not Path(old).is_absolute():
                data["last_db_path"] = str(legacy.parent / old)
        try:
            _write_file(path, data, migrate=True)
        except FileExistsError:
            return _read_file(path)
        except OSError as exc:
            logger.warning("未能迁移 %s，本次仍可使用旧配置：%s", name, exc)
    return data


def _read_or_default(name):
    try:
        return _load(name)
    except (OSError, ValueError) as exc:
        logger.warning("无法读取 %s，将使用默认设置：%s", name, exc)
        return {}


def read_preferences() -> dict:
    return _read_or_default("preferences.json")


def _update(name, values):
    # 保存前重新读取，保留其他设置项。不能用默认值覆盖读取失败或损坏的文件。
    data = _load(name)
    data.update(values)
    _write_file(config_dir() / name, data)


def write_preferences(values: dict):
    _update("preferences.json", values)


def load_last_db_path():
    value = _read_or_default("app_config.json").get("last_db_path")
    if isinstance(value, str) and Path(value).is_absolute():
        return value
    return None


def save_last_db_path(db_path):
    try:
        _update("app_config.json", {"last_db_path": os.path.abspath(db_path) if db_path else None})
    except (OSError, ValueError) as exc:
        logger.warning("无法保存上次打开的数据库路径：%s", exc)

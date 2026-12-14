"""mitmscope 目录与 DB/runtime/log 路径 helpers。"""

import json
import os
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

# Keep runtime state private regardless of the selected database folder.
#
# 运行信息含本机访问凭据，切换数据库目录后仍仅限当前用户读取。
MITMSCOPE_DIR_MODE = 0o700


def mitmscope_dir() -> Path:
    """返回 ~/.mitmscope 目录路径。"""
    return Path.home() / ".mitmscope"


def ensure_mitmscope_dir() -> Path:
    """确保 ~/.mitmscope 存在、权限为 0700，并返回其路径。"""
    path = mitmscope_dir()
    path.mkdir(parents=True, exist_ok=True, mode=MITMSCOPE_DIR_MODE)
    path.chmod(MITMSCOPE_DIR_MODE)
    return path


@dataclass(frozen=True)
class DesktopPreferences:
    auto_start: bool = True
    directory: str | None = None

    @property
    def database_dir(self) -> Path:
        return Path(self.directory) if self.directory else mitmscope_dir()

    def checked_database_dir(self) -> Path:
        directory = self.database_dir
        if not directory.is_dir() or not os.access(directory, os.W_OK | os.X_OK):
            raise ValueError(
                "The configured MITMScope database directory is unavailable"
            )
        # Recheck collisions at startup because folder contents can change.
        #
        # 目录内容可能在选择后发生变化。保存设置和启动服务时都检查同名文件，避免误写。
        for name in ("traffic.db", "mock.db"):
            db = directory / name
            if db.is_symlink() or (
                db.exists() and (not db.is_file() or not os.access(db, os.W_OK))
            ):
                raise ValueError("Database path is not a writable file")
            if db.exists() and db.stat().st_size:
                with db.open("rb") as existing:
                    if existing.read(16) != b"SQLite format 3\0":
                        raise ValueError("Existing database is not a SQLite file")
        return directory

    @classmethod
    def read(cls) -> "DesktopPreferences":
        path = mitmscope_dir() / "desktop.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return cls()
        prefs = cls(**data)
        if not isinstance(prefs.auto_start, bool) or (
            prefs.directory is not None and not Path(prefs.directory).is_absolute()
        ):
            raise ValueError("Invalid MITMScope desktop preferences")
        return prefs

    def save(self) -> None:
        # Keep discovery and preferences private even when databases live elsewhere.
        #
        # 数据库可以放到外部目录，但运行信息和设置仍保留在原来的私有目录中。
        root = ensure_mitmscope_dir()
        with tempfile.NamedTemporaryFile(
            dir=root, delete=False, mode="w", encoding="utf-8"
        ) as out:
            json.dump(asdict(self), out)
        try:
            os.replace(out.name, root / "desktop.json")
        finally:
            Path(out.name).unlink(missing_ok=True)


def traffic_db_path() -> Path:
    return DesktopPreferences.read().database_dir / "traffic.db"


def mock_db_path() -> Path:
    return DesktopPreferences.read().database_dir / "mock.db"


def runtime_json_path() -> Path:
    """返回 runtime.json 路径（~/.mitmscope/runtime.json）。"""
    return mitmscope_dir() / "runtime.json"


def control_log_path() -> Path:
    """返回控制服务日志路径（~/.mitmscope/control.log）。"""
    return mitmscope_dir() / "control.log"


def throttle_json_path() -> Path:
    """返回弱网配置路径（~/.mitmscope/throttle.json）。"""
    return mitmscope_dir() / "throttle.json"

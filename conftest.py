"""pytest 根配置：在导入 app.main（其模块级会创建默认 app）之前，
把默认数据根指到临时目录，避免在非 root 环境下尝试创建 /data。"""
import os
import tempfile
from pathlib import Path

os.environ.setdefault(
    "ARCHIVE_DATA_ROOT", str(Path(tempfile.mkdtemp(prefix="gw-archive-default-")))
)

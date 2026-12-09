#!/usr/bin/env python3
"""Update only Wismail's three numeric send limits in its private env file."""

import os
import re
import stat
import sys
import tempfile
from pathlib import Path


LIMITS = {
    "WISMAIL_DAILY_LIMIT": "2000",
    "WISMAIL_HOURLY_LIMIT": "180",
    "WISMAIL_MIN_INTERVAL_SECONDS": "20",
}
SETTING = re.compile(r"^(WISMAIL_(?:DAILY_LIMIT|HOURLY_LIMIT|MIN_INTERVAL_SECONDS))=(.*?)(\r?\n)?$")


def update(path):
    if path.is_symlink():
        raise ValueError("配置文件不能是符号链接")
    source = path.read_bytes()
    if b"\x00" in source:
        raise ValueError("配置文件包含无效字符")
    lines = source.decode("utf-8").splitlines(keepends=True)
    seen = set()
    output = []
    for line in lines:
        match = SETTING.match(line)
        if not match:
            output.append(line)
            continue
        key = match.group(1)
        if key in seen:
            raise ValueError("配置文件中有重复的发信限额字段：" + key)
        seen.add(key)
        output.append(key + "=" + LIMITS[key] + (match.group(3) or ""))
    missing = LIMITS.keys() - seen
    if missing:
        raise ValueError("配置文件缺少发信限额字段：" + ", ".join(sorted(missing)))
    updated = "".join(output).encode("utf-8")
    if updated == source:
        return False

    metadata = path.stat()
    fd, temporary = tempfile.mkstemp(prefix=".env.wismail-", dir=str(path.parent))
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, stat.S_IMODE(metadata.st_mode))
        if hasattr(os, "fchown"):
            os.fchown(fd, metadata.st_uid, metadata.st_gid)
        with os.fdopen(fd, "wb") as target:
            target.write(updated)
            target.flush()
            os.fsync(target.fileno())
        os.replace(temporary, str(path))
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return True


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("用法：update_limits.py PATH_TO_PRIVATE_ENV")
    changed = update(Path(sys.argv[1]))
    print("Wismail 发信限额配置已更新" if changed else "Wismail 发信限额配置已是目标值")

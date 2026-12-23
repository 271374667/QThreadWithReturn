#!/usr/bin/env python3
"""构建发布包到 outputs/01_dist/。

用法:
    python scripts/build_package.py
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DIST_DIR = PROJECT_ROOT / "outputs" / "01_dist"


class PackageBuilder:
    """构建 wheel 与 sdist 到 outputs/01_dist/。"""

    @staticmethod
    def build() -> int:
        """调用 uv build 生成发布包并列出产物。"""
        DIST_DIR.mkdir(parents=True, exist_ok=True)
        result = subprocess.run(
            ["uv", "build", "--out-dir", str(DIST_DIR)],
            cwd=PROJECT_ROOT,
        )
        if result.returncode != 0:
            return result.returncode
        for artifact in sorted(DIST_DIR.glob("qthreadwithreturn-*")):
            print(artifact.relative_to(PROJECT_ROOT))
        return 0

    @staticmethod
    def main() -> int:
        """命令行入口。"""
        return PackageBuilder.build()


if __name__ == "__main__":
    sys.exit(PackageBuilder.main())

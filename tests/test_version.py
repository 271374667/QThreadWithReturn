"""版本号一致性测试。"""

import re
from pathlib import Path

import qthreadwithreturn


class TestVersion:
    """校验包导出的版本号与 pyproject.toml 保持一致。"""

    def test_version_matches_pyproject(self):
        """__version__ 必须与 pyproject.toml 中的 project.version 一致。"""
        pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
        content = pyproject.read_text(encoding="utf-8")
        match = re.search(r'^version\s*=\s*"([^"]+)"', content, re.MULTILINE)
        assert match is not None, "pyproject.toml 缺少 project.version"
        assert qthreadwithreturn.__version__ == match.group(1)

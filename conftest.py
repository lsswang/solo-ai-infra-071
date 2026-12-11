# 根 conftest：确保从仓库根目录运行 pytest 时可导入 bridge_risk。
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

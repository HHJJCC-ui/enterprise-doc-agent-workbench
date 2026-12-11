"""已迁移到 scripts/run_eval.py（Task 14）。

保留本文件**只为兼容旧命令** `python -m app.eval.run_eval`，
不包含任何评估逻辑。新代码请使用：

    python -m scripts.run_eval --testset data/eval/rag_testset_v2.json --k 3 --user-id 52

为什么迁移：
    评估是离线 CLI，不是应用运行时的一部分。放在 app/ 下会让"app 是库"的边界模糊，
    也让 `python -m app.eval.run_eval` 的 sys.path 计算多一层（parent.parent 指向 app/ 而非 backend/）。
"""
import sys
import warnings
from pathlib import Path

# app/eval/run_eval.py -> backend/
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

_MSG = "app.eval.run_eval 已迁移到 scripts.run_eval，请改用 `python -m scripts.run_eval`"

# 给代码调用方（可被 filterwarnings 捕获）
warnings.warn(_MSG, DeprecationWarning, stacklevel=2)

# 给命令行用户：DeprecationWarning 默认被过滤掉，-m 运行时看不到，
# 所以额外显式打一行到 stderr。
if __name__ == "__main__":
    print(f"[Deprecated] {_MSG}", file=sys.stderr)

from scripts.run_eval import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())

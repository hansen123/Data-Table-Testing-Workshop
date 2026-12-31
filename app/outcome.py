"""执行结果的完整性判定与退出码。

为什么单独抽一个模块：
报告结论文案、CLI 退出码、回填完成度三处必须用同一套口径。此前报告只看
failed/errored，导致"全部用例未执行"也会显示"全部通过"；CLI 同样返回 0。
判定口径一旦分叉，调度平台和报告就会给出互相矛盾的结论。

约定：
- 只有 pass / fail / error 三种结果算"已验证"；
- skip（未执行、缺断言、回填缺行）不计入通过，也不计入失败；
- 只要有用例未验证，本次就不构成"完整验收"。
"""
from __future__ import annotations

EXIT_OK = 0          # 全部通过
EXIT_FAILED = 1      # 有用例失败（数据问题）
EXIT_ERROR = 2       # 执行异常 / 安全拦截 / 连接失败（环境问题）
EXIT_USAGE = 3       # 参数或前置条件错误
EXIT_INCOMPLETE = 4  # 未执行完（skip/缺证据），不能当作通过

#: 调度平台比较退出码时使用的严重度顺序（数值越大越严重）
_SEVERITY = {
    EXIT_OK: 0,
    EXIT_INCOMPLETE: 1,
    EXIT_FAILED: 2,
    EXIT_ERROR: 3,
}


def verified(total: int, passed: int, failed: int, errored: int, skipped: int) -> int:
    """本次真正被验证的用例数（不含 skip）。"""
    return min(total, passed + failed + errored)


def is_complete(total: int, passed: int, failed: int, errored: int, skipped: int) -> bool:
    """全部用例都拿到了可判定的结果，才算本次执行完整。"""
    if total <= 0:
        return False
    return passed + failed + errored >= total


def exit_code(total: int, passed: int, failed: int, errored: int, skipped: int) -> int:
    """把一次执行的结果映射成调度平台可判断的退出码。

    优先级：异常 > 失败 > 未完成 > 通过。
    有失败时返回 1（数据问题更该被人看），即使还有未执行的用例。
    """
    if total <= 0:
        return EXIT_INCOMPLETE
    if errored:
        return EXIT_ERROR
    if failed:
        return EXIT_FAILED
    if not is_complete(total, passed, failed, errored, skipped):
        return EXIT_INCOMPLETE
    if passed <= 0:
        return EXIT_INCOMPLETE
    return EXIT_OK


def worst_code(codes: list[int]) -> int:
    """多个项目/多次执行汇总时取最严重的一个（按业务严重度，不按数值大小）。"""
    if not codes:
        return EXIT_OK
    return max(codes, key=lambda c: _SEVERITY.get(c, _SEVERITY[EXIT_ERROR]))


def incomplete_note(total: int, passed: int, failed: int, errored: int,
                    skipped: int) -> str:
    """给报告/CLI 用的一句完成度说明；完整时返回空串。"""
    if is_complete(total, passed, failed, errored, skipped):
        return ""
    done = verified(total, passed, failed, errored, skipped)
    return (f"{total} 条用例中仅 {done} 条得到可判定结果，"
            f"{max(0, total - done)} 条未执行（skip）；本次不构成有效验收")

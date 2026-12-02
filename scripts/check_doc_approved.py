"""② 交付物门控：校验任务的 spec / api / plan 文档已 approved。

返回 (allow: bool, reason: str)。allow=False 时 reason 用于打印阻塞原因。

语义（与后端阶段门控 `task_stages._check_lifecycle_gate` 对齐）：
- 任务**未登记任何文档**（doc_statuses 与 doc_paths 均空）→ 放行并告警（向后兼容，
  不卡死历史任务 / 未跟踪任务）。
- 任务**已登记文档**（有 doc_paths 或任一 doc_statuses）→ 必须把要求的 kinds 全部
  推进到 approved，否则阻塞。

可通过环境变量覆盖：
- `MIO_DOC_GATE_KINDS`：逗号分隔的要求 kinds，默认 `spec,api,plan`。
- `MIO_DOC_GATE_STRICT=1`：连「未登记文档」的任务也强制要求（默认关闭）。

taskhub 不可达 / 查询异常 → 放行并告警（见方案 §7）。
"""
import os
import sys
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from doc_gate_common import block, get_task, warn_allow

DEFAULT_KINDS = ("spec", "api", "plan")
APPROVED = "approved"
_TRUE = ("1", "true", "yes", "on")


def required_kinds():
    """D18：env 只能**扩展**必需 kinds，不能缩减到默认集以下。"""
    raw = (os.environ.get("MIO_DOC_GATE_KINDS") or "").strip()
    if not raw:
        return list(DEFAULT_KINDS)
    got = [k.strip() for k in raw.split(",") if k.strip()]
    missing = [k for k in DEFAULT_KINDS if k not in got]
    if missing:
        sys.stderr.write(
            "[doc-gate] WARN MIO_DOC_GATE_KINDS 缺少默认项 %s，已自动补齐"
            "（此项不允许缩减）\n" % "/".join(missing))
        got = list(DEFAULT_KINDS) + [k for k in got if k not in DEFAULT_KINDS]
    return got


def is_strict():
    return (os.environ.get("MIO_DOC_GATE_STRICT") or "").strip().lower() in _TRUE


def forced_approved_allowed():
    return (os.environ.get("MIO_ALLOW_FORCED_DOC") or "").strip().lower() in _TRUE


def no_hub_allowed():
    return (os.environ.get("MIO_DOC_GATE_ALLOW_NO_HUB") or "").strip().lower() in _TRUE


# 只有「真正参与文档链」的 kind 才算 tracked；review/readme/changelog 这类
# 挂 doc_paths 的元数据文档不能触发 spec/api/plan 强制（0712a33e 误伤回归）。
_TRACKING_KINDS = ("requirement", "spec", "api", "plan", "architecture", "data-model", "test")


def _collect_statuses(kinds, statuses):
    """返回 (未批准项, force 绕过项)。"""
    missing, forced = [], []
    for kind in kinds:
        entry = statuses.get(kind) or {}
        st = entry.get("state")
        if st != APPROVED:
            missing.append("%s=%s" % (kind, st or "未登记/草稿"))
        elif entry.get("forced") and not forced_approved_allowed():
            # D18：force 批准与正常批准不能再无差别——push 环节显式拦一次。
            forced.append(kind)
    return missing, forced


def check_doc_approved(task_id, task=None, strict=None):
    if strict is None:
        strict = is_strict()
    if task is None:
        # D08：strict（task 分支默认）下查询失败必须 fail-closed，
        # 显式 MIO_DOC_GATE_ALLOW_NO_HUB=1 才回退到放行。
        try:
            task = get_task(task_id)
        except (urllib.error.URLError, OSError) as e:
            if strict and not no_hub_allowed():
                return block("无法连接 taskhub（%s），无法验证文档批准状态；"
                             "设 MIO_DOC_GATE_ALLOW_NO_HUB=1 可显式跳过" % e)
            return warn_allow("无法连接 taskhub（%s），跳过文档批准校验" % e)
        except Exception as e:
            if strict and not no_hub_allowed():
                return block("查询任务 %s 失败：%s（设 MIO_DOC_GATE_ALLOW_NO_HUB=1 可显式跳过）"
                             % (task_id, e))
            return warn_allow("查询任务 %s 失败：%s" % (task_id, e))

    kinds = required_kinds()
    statuses = task.get("doc_statuses") or {}
    paths = task.get("doc_paths") or {}
    # D08：tracked 不再只看 doc_statuses——登记了文档链路径也算出已跟踪。
    # 但只认参与文档链的 kind，避免 review/readme/changelog 误伤（0712a33e）。
    tracked = bool(statuses) or any(k in paths for k in _TRACKING_KINDS)

    if not tracked and not strict:
        return warn_allow(
            "任务 %s 未登记生命周期文档，跳过 %s 批准校验（设 MIO_DOC_GATE_STRICT=1 可强制）"
            % (task_id, "/".join(kinds))
        )

    missing, forced = _collect_statuses(kinds, statuses)
    if forced:
        return block(
            "任务 %s 的 %s 是 force 绕过质量门批准的，禁止无确认推送：\n"
            "  → 补齐文档后重新批准；确需推送带 MIO_ALLOW_FORCED_DOC=1"
            % (task_id, "/".join(forced)))
    if missing:
        return block(
            "任务 %s 的文档尚未批准，禁止推送：%s\n"
            "  → 先在 DocPanel / taskhub 将 %s 推进到 approved，再 push"
            % (task_id, "，".join(missing), "、".join(kinds))
        )
    return (True, "任务 %s 的 %s 均已 approved ✅" % (task_id, "/".join(kinds)))


if __name__ == "__main__":
    tid = sys.argv[1] if len(sys.argv) > 1 else None
    if not tid:
        print("用法：check_doc_approved.py <task_id>")
        sys.exit(2)
    allow, reason = check_doc_approved(tid)
    print(reason)
    sys.exit(0 if allow else 1)

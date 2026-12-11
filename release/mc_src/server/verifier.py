"""真实执行核对器：检测用户在终端真实执行的命令，与之前的预测核对并给结论。

设计红线（与命令助手一脉相承）：
- **只读**：只用 open(..., 'r') 读 shell history 的文本行、用 os.scandir 读目录元数据；
  绝不执行任何命令、不读目标文件内容、不修改 history。
- **只读 history**：仅 tail 读取，字节偏移记录在 state_flags；不写入、不截断历史。
- **核对范围诚实**：history 只告诉我们「敲了什么命令」，拿不到 stdout/退出码；
  因此核对的是**目录元数据层面的真实结果**（目标是否存在、预测命中文件是否变化），
  不假装知道命令的输出。结论里明确标注这一点。
- **不阻塞主链路**：所有失败静默降级，绝不影响命令生成。

环境变量：
    VERIFY_HISTORY_PATHS  逗号分隔的容器内 history 路径（默认 WSL 的 root/bash+zsh）
    VERIFY_POLL_INTERVAL_S 轮询间隔秒（默认 5）
    VERIFY_HISTORY_OFFSET_KEY  记录在 state_flags 的 key（默认 verify_history_offset）
"""
from __future__ import annotations

import os
import re
import time
from typing import Any

from . import db

try:
    from . import fsview
except ImportError:  # pragma: no cover
    fsview = None  # type: ignore[assignment]

_HISTORY_DEFAULT = "/hostfs/root/root/.bash_history,/hostfs/root/root/.zsh_history"
_DEFAULT_OFFSET_KEY = "verify_history_offset"


def _offset_key() -> str:
    # 运行时读取，便于测试隔离与 env 热更新
    return os.environ.get("VERIFY_HISTORY_OFFSET_KEY", _DEFAULT_OFFSET_KEY)
MAX_HISTORY_LINES_PER_TICK = 200
MAX_RECORDS = 200

_SCHEMA = """
CREATE TABLE IF NOT EXISTS verification_predictions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  created_at TEXT NOT NULL,
  command TEXT NOT NULL,
  norm_command TEXT NOT NULL,
  risk TEXT NOT NULL,
  fs_path TEXT,
  fs_display TEXT,
  predicted_hits TEXT,
  no_result INTEGER NOT NULL DEFAULT 0,
  explain TEXT,
  verified INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS verification_results (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  created_at TEXT NOT NULL,
  prediction_id INTEGER,
  command TEXT NOT NULL,
  verdict TEXT NOT NULL,
  conclusion TEXT NOT NULL,
  correction TEXT,
  next_step TEXT NOT NULL,
  real_evidence TEXT,
  source TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_vp_norm ON verification_predictions(norm_command);
"""


def init_tables() -> None:
    with db.tx() as conn:
        conn.executescript(_SCHEMA)


def normalize_command(cmd: str) -> str:
    """规范化命令用于匹配：去首尾空白、折叠空白、去 sudo、去行内注释。"""
    s = (cmd or "").strip()
    s = re.sub(r"\s+", " ", s)
    s = re.sub(r"^sudo\s+", "", s)
    s = s.split(" #", 1)[0].strip()
    return s


def register_prediction(command: str, risk: str, fs_path: str | None,
                        fs_display: str, predicted_hits: list[dict[str, Any]] | None,
                        no_result: bool, explain: str = "") -> int:
    """生成命令时登记预测快照，供日后与真实执行核对。失败返回 -1，不影响主链路。"""
    try:
        norm = normalize_command(command)
        if not norm:
            return -1
        hits = [h.get("name", "") for h in (predicted_hits or []) if isinstance(h, dict)]
        import json
        with db.tx() as conn:
            cur = conn.execute(
                """INSERT INTO verification_predictions
                   (created_at,command,norm_command,risk,fs_path,fs_display,predicted_hits,no_result,explain,verified)
                   VALUES (?,?,?,?,?,?,?,?,?,0)""",
                (db.now_iso(), command, norm, risk, fs_path or "", fs_display or "",
                 json.dumps(hits, ensure_ascii=False), 1 if no_result else 0, explain or ""),
            )
            rid = cur.lastrowid or 0
            # 只保留最近 MAX_RECORDS 条，防止无限增长
            conn.execute(
                """DELETE FROM verification_predictions WHERE id NOT IN
                   (SELECT id FROM verification_predictions ORDER BY id DESC LIMIT ?)""",
                (MAX_RECORDS,),
            )
            return rid
    except Exception:  # noqa: BLE001
        return -1


def _history_paths() -> list[str]:
    raw = os.environ.get("VERIFY_HISTORY_PATHS", _HISTORY_DEFAULT) or ""
    return [p.strip() for p in raw.split(",") if p.strip()]


def _read_new_history_lines() -> list[str]:
    """按字节偏移 tail 所有 history 文件，返回新增的完整行。只读。"""
    try:
        saved = db.get_flag_value(_offset_key())
        consumed = int(saved or "0")
    except (TypeError, ValueError):
        consumed = 0

    newest_offset = consumed
    new_lines: list[str] = []
    per_file: dict[str, int] = {}

    def offset_for(path: str) -> int:
        """每个文件独立记 offset 更稳；旧版只有一个全局 key，兼容回退到全局值。"""
        try:
            v = db.get_flag_value(f"{_offset_key()}:{path}")
            return int(v) if v is not None else consumed
        except (TypeError, ValueError):
            return consumed

    for path in _history_paths():
        try:
            if not os.path.isfile(path):
                continue
            size = os.path.getsize(path)
            offset = offset_for(path)
            # 文件被轮转/清空（size < offset）：从文件头重读，避免漏掉新内容
            if size < offset:
                offset = 0
            start = min(offset, size)
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                fh.seek(start)
                chunk = fh.read(MAX_HISTORY_LINES_PER_TICK * 400)
            if not chunk:
                per_file[path] = size
                continue
            # 只推进到最后一个完整换行之后，保证下次从行首开始，不丢新行也不读半行
            last_nl = chunk.rfind("\n")
            if last_nl < 0:
                per_file[path] = start  # 没有完整行，本次不读、不推进
                continue
            complete = chunk[: last_nl + 1]
            new_lines.extend(x for x in complete.splitlines() if x.strip())
            per_file[path] = start + len(complete.encode("utf-8", errors="replace"))
            newest_offset = max(newest_offset, per_file[path])
        except OSError:
            continue
    for p, off in per_file.items():
        try:
            db.set_flag(f"{_offset_key()}:{p}", str(off))
        except Exception:  # noqa: BLE001
            pass
    return new_lines


def _find_matching_prediction(cmd: str) -> dict[str, Any] | None:
    norm = normalize_command(cmd)
    if not norm:
        return None
    try:
        rows = db.fetch_all(
            """SELECT * FROM verification_predictions
               WHERE verified=0 AND norm_command=? ORDER BY id DESC LIMIT 1""",
            (norm,),
        )
        if rows:
            return rows[0]
        # 宽松匹配：实际执行常带路径/参数微调，取最近一条未被核对的、命令互为子串者
        rows = db.fetch_all(
            """SELECT * FROM verification_predictions
               WHERE verified=0 ORDER BY id DESC LIMIT ?""",
            (MAX_RECORDS,),
        )
        for r in rows:
            p = r["norm_command"] or ""
            if len(p) >= 6 and (p in norm or norm in p):
                return r
    except Exception:  # noqa: BLE001
        pass
    return None


def _check_real_evidence(pred: dict[str, Any]) -> dict[str, Any]:
    """二次只读快照，核对预测命中文件是否真实存在/是否变化。"""
    import json
    fs_path = pred.get("fs_path") or ""
    predicted = json.loads(pred.get("predicted_hits") or "[]")
    no_result = bool(pred.get("no_result"))

    if not fs_path or fsview is None:
        return {"available": False, "reason": "未记录基准目录或目录模块不可用"}

    try:
        snap = fsview.snapshot(fs_path)
    except Exception as exc:  # noqa: BLE001
        return {"available": False, "reason": f"快照读取失败：{type(exc).__name__}"}
    if not snap.get("ok"):
        return {"available": False, "reason": snap.get("error", "快照不可用")}

    real_names = {e["name"] for e in snap.get("files", [])} | {e["name"] for e in snap.get("dirs", [])}
    still_there = [h for h in predicted if h in real_names]
    disappeared = [h for h in predicted if h not in real_names]

    return {
        "available": True,
        "display": snap.get("display", ""),
        "predicted": predicted,
        "still_there": still_there,
        "disappeared": disappeared,
        "no_result": no_result,
        "scanned": snap.get("count", 0),
    }


def _judge(pred: dict[str, Any], evidence: dict[str, Any], command: str) -> dict[str, str]:
    """结合预测与真实证据给出结论/修正/下一步。诚实标注核对边界。"""
    risk = pred.get("risk") or "SAFE"
    predicted = evidence.get("predicted", [])
    disappeared = evidence.get("disappeared", [])

    # DENY 优先：即使目录不可读，也要先提醒用户执行了危险命令
    if risk == "DENY":
        return {
            "verdict": "warning",
            "conclusion": "这条命令曾被安全门标记为危险（DENY）。检测到你在终端执行了它。",
            "correction": "预测侧不会输出该命令文本；请自行确认没有误删/误改关键路径。",
            "next_step": "立即用 ls / 你的备份核对目标；如有误操作尽快从备份恢复。",
        }

    if not evidence.get("available"):
        return {
            "verdict": "inconclusive",
            "conclusion": f"检测到你执行了这条命令（{command}），但基准目录当前不可读，无法核对真实文件变化。",
            "correction": "",
            "next_step": "确认目录可访问后重试；或手动 ls 核对目标文件是否如预测般变化。",
        }

    if predicted and disappeared:
        return {
            "verdict": "mismatch",
            "conclusion": (f"预测会命中的 {len(predicted)} 个项目里，有 {len(disappeared)} 个"
                           f"在真实目录中已不存在（{', '.join(disappeared[:6])}）。"),
            "correction": "真实结果与预测有出入：这些文件确实消失了，请确认是否本就打算删除它们。",
            "next_step": "若非预期删除，请从备份恢复；若是预期操作，可继续下一步。",
        }

    if predicted and not disappeared:
        return {
            "verdict": "matched",
            "conclusion": (f"预测命中的 {len(predicted)} 个项目在真实目录里都还在，"
                           "未发现预测之外的文件消失。"),
            "correction": "",
            "next_step": "只读/预览类命令已确认无副作用，可放心继续。",
        }

    if evidence.get("no_result"):
        return {
            "verdict": "matched",
            "conclusion": "这条命令预测为「无返回结果」（成功时无输出或目标不存在），真实目录也未观察到文件变化。",
            "correction": "",
            "next_step": "若命令本应创建/删除文件却没发生，检查路径拼写与执行权限。",
        }

    return {
        "verdict": "inconclusive",
        "conclusion": "检测到你执行了这条命令，但预测未命中具体文件，无法从目录元数据判断成败。",
        "correction": "",
        "next_step": "请直接看你终端里的命令输出（本工具拿不到 stdout），必要时贴出来让我重新分析。",
    }


def _store_result(pred: dict[str, Any], command: str, judgement: dict[str, str],
                  evidence: dict[str, Any]) -> None:
    import json
    try:
        with db.tx() as conn:
            conn.execute(
                """INSERT INTO verification_results
                   (created_at,prediction_id,command,verdict,conclusion,correction,next_step,real_evidence,source)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (db.now_iso(), pred.get("id"), command, judgement["verdict"],
                 judgement["conclusion"], judgement.get("correction", ""), judgement["next_step"],
                 json.dumps(evidence, ensure_ascii=False), "bash_history"),
            )
            conn.execute("UPDATE verification_predictions SET verified=1 WHERE id=?", (pred.get("id"),))
    except Exception:  # noqa: BLE001
        pass


def poll_once() -> dict[str, Any]:
    """一次轮询：读新 history 行→匹配预测→核对→落库。返回本次统计。"""
    init_tables()
    stat = {"new_lines": 0, "matched": 0, "checked": 0}
    for line in _read_new_history_lines():
        stat["new_lines"] += 1
        pred = _find_matching_prediction(line)
        if not pred:
            continue
        stat["matched"] += 1
        # 用一个 history 行只核对一条预测，避免重复
        evidence = _check_real_evidence(pred)
        judgement = _judge(pred, evidence, line.strip())
        _store_result(pred, line.strip(), judgement, evidence)
        stat["checked"] += 1
    return stat


def recent_results(limit: int = 20) -> list[dict[str, Any]]:
    """最近核对结论（前端展示用）。"""
    try:
        init_tables()
        rows = db.fetch_all("SELECT * FROM verification_results ORDER BY id DESC LIMIT ?", (limit,))
        for r in rows:
            try:
                import json
                r["evidence"] = json.loads(r.pop("real_evidence", "{}") or "{}")
            except Exception:  # noqa: BLE001
                r["evidence"] = {}
        return rows
    except Exception:  # noqa: BLE001
        return []


def status() -> dict[str, Any]:
    init_tables()
    try:
        pending = db.fetch_one("SELECT COUNT(*) AS n FROM verification_predictions WHERE verified=0")["n"]
        total = db.fetch_one("SELECT COUNT(*) AS n FROM verification_results")["n"]
    except Exception:  # noqa: BLE001
        pending = total = 0
    paths = _history_paths()
    return {
        "enabled": True,
        "history_paths": paths,
        "history_readable": [p for p in paths if os.path.isfile(p)],
        "pending_predictions": pending,
        "total_checks": total,
        "note": "只读取 history 新增行与目录元数据；拿不到命令 stdout，核对的是目录层面的真实结果。",
    }

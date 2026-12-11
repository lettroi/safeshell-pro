"""真实执行核对器测试：只读检测、命令匹配、结论判定、零执行原语。

用临时 DB 与临时 history 文件，绝不碰真实 margin.db / .bash_history。
"""
from __future__ import annotations

import ast
import os

import pytest

from server import db, verifier


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    """临时 DB + 临时 history 文件。"""
    monkeypatch.setattr(db, "db_path", lambda: tmp_path / "verify.db")
    hist = tmp_path / ".bash_history"
    hist.write_text("", encoding="utf-8")
    monkeypatch.setenv("VERIFY_HISTORY_PATHS", str(hist))
    monkeypatch.setenv("VERIFY_HISTORY_OFFSET_KEY", "verify_test_offset")
    verifier.init_tables()
    # db.get_flag/set_flag 依赖 state_flags 表；临时库需补建
    with db.tx() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS state_flags (`key` TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL)")
    return hist


# ---- 规范化与匹配 ----
def test_normalize_command():
    assert verifier.normalize_command("  sudo   ls  -la  /tmp  ") == "ls -la /tmp"
    assert verifier.normalize_command("rm -rf x # 注释") == "rm -rf x"


def test_register_and_match(isolated):
    rid = verifier.register_prediction(
        command="find . -name '*.log'", risk="SAFE", fs_path="proj",
        fs_display="/root/safeshell-pro", predicted_hits=[{"name": "a.log"}],
        no_result=False, explain="查找日志",
    )
    assert rid > 0
    matched = verifier._find_matching_prediction("find . -name '*.log'")
    assert matched and matched["id"] == rid


# ---- history 新增行只读检测 ----
def test_read_new_history_lines_incremental(isolated):
    with open(isolated, "a", encoding="utf-8") as fh:
        fh.write("ls -la\n")
    lines = verifier._read_new_history_lines()
    assert "ls -la" in lines
    # 第二次不应重复读
    assert verifier._read_new_history_lines() == []
    with open(isolated, "a", encoding="utf-8") as fh:
        fh.write("pwd\n")
    lines2 = verifier._read_new_history_lines()
    assert lines2 == ["pwd"]


def test_history_rotation_from_start(isolated):
    with open(isolated, "a", encoding="utf-8") as fh:
        fh.write("echo one\n")
    verifier._read_new_history_lines()
    # 文件被清空重写且变短（模拟轮转），应从头读
    isolated.write_text("pwd\n", encoding="utf-8")
    assert "pwd" in verifier._read_new_history_lines()


# ---- 结论判定 ----
def test_judge_matched():
    pred = {"risk": "SAFE"}
    ev = {"available": True, "predicted": ["a.log", "b.log"], "disappeared": [], "no_result": False}
    j = verifier._judge(pred, ev, "find . -name '*.log'")
    assert j["verdict"] == "matched"
    assert "下一步" not in j["conclusion"]  # 结论与下一步分离
    assert j["next_step"]


def test_judge_mismatch():
    pred = {"risk": "SAFE"}
    ev = {"available": True, "predicted": ["a.log"], "disappeared": ["a.log"], "no_result": False}
    j = verifier._judge(pred, ev, "rm a.log")
    assert j["verdict"] == "mismatch"
    assert "a.log" in j["conclusion"]


def test_judge_deny_warning():
    pred = {"risk": "DENY"}
    ev = {"available": False}
    j = verifier._judge(pred, ev, "rm -rf /etc")
    assert j["verdict"] == "warning"
    assert "危险" in j["conclusion"]


def test_judge_no_result():
    pred = {"risk": "CAUTION"}
    ev = {"available": True, "predicted": [], "disappeared": [], "no_result": True}
    j = verifier._judge(pred, ev, "mkdir x")
    assert j["verdict"] == "matched"
    assert "无返回结果" in j["conclusion"]


# ---- 全链路：登记→history 执行→核对落库 ----
def test_poll_once_end_to_end(isolated, monkeypatch):
    verifier.register_prediction(
        command="pwd", risk="SAFE", fs_path="", fs_display="/",
        predicted_hits=[], no_result=True, explain="",
    )
    with open(isolated, "a", encoding="utf-8") as fh:
        fh.write("pwd\n")
    stat = verifier.poll_once()
    assert stat["matched"] >= 1 and stat["checked"] >= 1
    results = verifier.recent_results(5)
    assert results and results[0]["command"] == "pwd"
    assert results[0]["verdict"] in {"matched", "mismatch", "inconclusive", "warning"}
    assert results[0]["next_step"]


# ---- 零执行原语（AST） ----
def test_verifier_no_exec_primitives():
    tree = ast.parse(open(verifier.__file__, encoding="utf-8").read())
    imported = set()
    called = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                called.add(node.func.id)
            elif isinstance(node.func, ast.Attribute):
                called.add(node.func.attr)
    assert not ({"subprocess", "commands", "pty", "shlex"} & imported), "核对器引入执行模块"
    assert not ({"system", "popen", "spawn", "Popen", "run", "eval", "exec"} & called), "核对器调用执行原语"
    # open() 只允许读模式：AST 检查每个 open 调用的模式参数是 'r' 或省略
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "open":
            mode = None
            if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant):
                mode = node.args[1].value
            for kw in node.keywords:
                if kw.arg == "mode" and isinstance(kw.value, ast.Constant):
                    mode = kw.value.value
            assert mode in (None, "r"), f"核对器用了非只读模式打开：{mode}"

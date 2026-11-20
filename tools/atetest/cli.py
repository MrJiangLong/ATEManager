"""ate-cli：给非 Python 程序的**常驻**接入通道（stdin/stdout JSON-lines）。

只提供一种形态：进程常驻，按行收发 JSON。宿主（C#/LabVIEW/bat/任意语言）只需：
    1. 启动一次：ate-cli --url ... --key ... --station ...（--state 可省略，断点自动管理）
    2. 写一行 JSON 请求 → 读一行 JSON 响应（按 id 配对，事件行看 event 字段）
    3. 非 0 的 exit 即代表业务拦截/网络不可达，宿主据此停机

启动即探测服务端（GET /api/health，1s）：不可达直接退出码 12（fail-fast）。

请求示例：
    {"id": 1, "cmd": "check-in", "sn": "C020001", "model": "DPO4054B", "fw": "V3.20"}
    {"id": 2, "cmd": "checkpoint", "case": "cal_dc", "result": "PASS"}
    {"id": 3, "cmd": "check-out"}
    {"cmd": "quit"}

约定：stdout 只输出 JSON（日志走 stderr）；退出码 0 放行 / 10 业务拦截 / 11 失锁 /
12 网络不可达 / 130 被中断（Ctrl+C）。

机台编号统一为 <电脑名>-<工位>，工位由 --station 传入（同一台电脑上按工位
各建一个机台档案）。不传工位时只用电脑名（调试场景）；已带电脑名前缀的值
不会重复添加（幂等）。工位只参与生成编号，实际绑定仍在 Web 端「机台管理」维护。
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import signal
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))

import api as ate

""" 跨平台编码：Windows 默认 GBK 会让中文响应/请求变成非 UTF-8 字节，宿主解析即失败。
CLI 与宿主的契约固定为 UTF-8（JSON 标准编码），三端统一。 """
for _stream in (sys.stdin, sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_ERROR = 1
EXIT_BLOCKED = 10
EXIT_NETWORK = 12
EXIT_LOCK_LOST = 11
EXIT_SIGINT = 130

CLI_VERSION = "1.0.0"


"""serve 模式下的响应收集器：处理器照常 emit，由 serve 循环统一补 id/exit 后输出。"""
_SINK: Dict[str, Any] = {"buf": None}
"""stdout 写锁：心跳线程（失锁事件）与主线程（命令响应）可能并发写，必须串行化。"""
_WRITE_LOCK = threading.Lock()


def _write_line(payload: Dict[str, Any]) -> None:
    line = json.dumps(payload, ensure_ascii=False, default=str) + "\n"
    with _WRITE_LOCK:
        sys.stdout.write(line)
        sys.stdout.flush()


def emit(payload: Dict[str, Any]) -> None:
    """stdout 只输出 JSON（单行），供宿主程序稳定解析。"""
    sink = _SINK["buf"]
    if sink is not None:
        sink.append(payload)
        return
    _write_line(payload)


def log(text: str) -> None:
    """诊断信息一律走 stderr，避免污染 stdout 的 JSON。"""
    sys.stderr.write(text.rstrip() + "\n")
    sys.stderr.flush()


def _result(value: str) -> str:
    v = (value or "").strip().upper()
    if v in ("PASS", "FAIL", "SKIP"):
        return v
    if v in ("PASSED", "FAILED", "SKIPPED"):
        return v[:-2]
    raise SystemExit(_fail("invalid_result", f"result 只接受 PASS/FAIL/SKIP，收到 {value!r}"))


def _fail(code: str, message: str, exit_code: int = EXIT_ERROR, data: Any = None) -> int:
    emit({"ok": False, "code": code, "message": message, "data": data or {}})
    return exit_code


def _items_from_json(raw: Any) -> List[dict]:
    """--items 传字符串（CLI）；serve 模式可直接传数组/对象。"""
    if not raw:
        return []
    if isinstance(raw, (list, dict)):
        parsed = raw
    else:
        try:
            parsed = json.loads(raw)
        except ValueError as exc:
            raise SystemExit(_fail("invalid_items", f"--items 必须是 JSON 数组：{exc}"))
    if isinstance(parsed, dict):
        parsed = [parsed]
    if not isinstance(parsed, list):
        raise SystemExit(_fail("invalid_items", "--items 必须是 JSON 数组"))
    items = []
    for it in parsed:
        if not isinstance(it, dict) or not it.get("case_id"):
            raise SystemExit(_fail("invalid_items", "每条 item 必须含 case_id"))
        items.append(it)
    return items


PROBE_PATH = "/api/health"
PROBE_TIMEOUT_SEC = 1.0      # 就绪探测固定超时：不可达即 fail-fast，不做可调


def probe_server(client: "ate.AteClient", timeout: float = 1.0) -> "tuple[bool, int]":
    """服务端探针：GET /api/health（短超时、无重试、不发业务请求）。

    返回 (连得上, HTTP 状态码)：
    - 连得上 = 拿到了任何 HTTP 响应（含 4xx/5xx）——只证明网络通
    - 健康 = 状态码 < 500（服务端自检通过，业务命令才可能成功）
    连接层失败（拒绝/超时/DNS）→ (False, 0)
    """
    url = client.http.base_url.rstrip("/") + PROBE_PATH
    try:
        with ate._OPENER.open(urllib.request.Request(url, method="GET"), timeout=timeout) as resp:
            return True, int(getattr(resp, "status", 200))
    except urllib.error.HTTPError as exc:
        return True, int(getattr(exc, "code", 500))
    except Exception:
        return False, 0


def build_client(args: argparse.Namespace) -> "ate.AteClient":
    """serve 模式复用同一客户端（心跳线程、连接、内存会话），一次性子命令按参数新建。"""
    shared = getattr(args, "_client", None)
    if shared is not None:
        return shared
    state_path = resolve_state_path(args)
    return ate.AteClient(
        args.url,
        args.key,
        client_id=resolve_client_id(args),
        app_version=args.app,
        state_file=state_path,
        timeout=args.timeout,
    )


def load_session(client: "ate.AteClient", args: argparse.Namespace) -> "ate.SessionState":
    """从断点恢复会话（每个子命令都是独立进程，状态必须落盘）。"""
    if client.state and client.state.passthrough:
        return client.state
    if client.state and client.state.session_id:
        return client.state
    path = ate.state_path_for(resolve_state_path(args), getattr(args, "sn", ""))
    if path is None:
        raise SystemExit(_fail("no_session", "缺少 --state（或环境变量 ATE_STATE_FILE）"))
    state = ate.SessionState.load(path)
    if state is None or not state.session_id:
        raise SystemExit(_fail("no_session", f"会话不存在或已结束：{path}（请先 check-in）"))
    client.state = state
    return state


def load_local_state(args: argparse.Namespace) -> Optional["ate.SessionState"]:
    """按解析后的断点路径读本地会话（自动/显式同一口径）；无会话返回 None。"""
    path = ate.state_path_for(resolve_state_path(args), getattr(args, "sn", ""))
    if path is None:
        return None
    state = ate.SessionState.load(path)
    return state if (state and state.session_id) else None


def _passthrough_guard(client: "ate.AteClient", command: str) -> bool:
    """直通模式下拒绝有会话语义的命令：明确报错，绝不返回假成功/假 ACK。"""
    if not (client.state and client.state.passthrough):
        return False
    emit({
        "ok": False,
        "code": "passthrough_mode",
        "message": (f"{command} 不适用直通模式：用例由宿主自备，服务端不提供会话与盖章；"
                    "请按 check-in 响应 passthrough=true 的分支执行"),
        "exit": EXIT_BLOCKED,
    })
    return True


def cmd_resolve(args: argparse.Namespace) -> int:
    client = build_client(args)
    data = client.resolve()
    emit({"ok": True, "command": "resolve", "data": data})
    return EXIT_OK


def _as_cases(value: Any) -> List[str]:
    """用例序列兼容单值/数组（CLI: --case 多次；serve: "case": ["a","b"]）。"""
    if not value:
        return []
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value if str(v).strip()]
    return [str(value)]


def cmd_case_list(args: argparse.Namespace) -> int:
    cases = _as_cases(getattr(args, "case", None))
    if not cases:
        return _fail("invalid_cases", "至少需要一个 case", EXIT_USAGE)
    client = build_client(args)
    data = client.report_case_list(resolve_client_id(args), args.model, cases)
    emit({"ok": True, "command": "case-list", "data": data})
    return EXIT_OK


def cmd_check_in(args: argparse.Namespace) -> int:
    if not (args.sn and args.model and args.fw):
        return _fail("missing_args", "check-in 需要 sn/model/fw", EXIT_USAGE)
    client = build_client(args)
    state = client.check_in(
        args.sn, args.model, args.fw,
        case_ids=_as_cases(getattr(args, "case", None)) or None,
        resume=not getattr(args, "no_resume", False),
    )
    if getattr(args, "no_heartbeat", False):
        """ 宿主自行按需发 heartbeat：停掉 SDK 自动启动的后台线程 """
        client.stop_heartbeat()
    emit({
        "ok": True,
        "command": "check-in",
        "data": {
            "sn": state.sn,
            "session_id": state.session_id,
            "lock_token": state.lock_token,
            "station_id": state.station_id,
            "attempt": state.attempt,
            "passthrough": state.passthrough,
            "checkout_id": state.checkout_id,
            "completed_case_ids": list(state.completed_case_ids or []),
            "retry_case_ids": list(state.retry_case_ids or []),
            "mandatory_case_ids": list(state.mandatory_case_ids or []),
        },
    })
    return EXIT_OK


def cmd_heartbeat(args: argparse.Namespace) -> int:
    """单次保活（常驻模式下 check-in 已自动起后台心跳，这里用于宿主要求即时续期）。"""
    client = build_client(args)
    load_session(client, args)
    if _passthrough_guard(client, "heartbeat"):
        return EXIT_BLOCKED
    data = client.heartbeat()
    emit({"ok": True, "command": "heartbeat", "data": data})
    return EXIT_OK


def cmd_checkpoint(args: argparse.Namespace) -> int:
    client = build_client(args)
    load_session(client, args)
    if _passthrough_guard(client, "checkpoint"):
        return EXIT_BLOCKED
    batch = _items_from_json(getattr(args, "items", None))
    case_id = _as_cases(args.case)
    if case_id:
        item: Dict[str, Any] = {"case_id": case_id[0], "result": _result(args.result)}
        if args.duration is not None:
            item["duration_ms"] = int(args.duration)
        if args.values:
            if isinstance(args.values, (dict, list)):
                item["values"] = args.values
            else:
                try:
                    item["values"] = json.loads(args.values)
                except ValueError as exc:
                    return _fail("invalid_values", f"--values 必须是 JSON：{exc}", EXIT_USAGE)
        batch.append(item)
    if not batch:
        return _fail("missing_args", "checkpoint 需要 case（或 items）", EXIT_USAGE)
    merged = client.checkpoint(batch)
    emit({"ok": True, "command": "checkpoint", "data": {
        "merged_count": merged,
        "reported": len(batch),
        "completed_case_ids": list(client.state.completed_case_ids or []) if client.state else [],
        "retry_case_ids": list(client.state.retry_case_ids or []) if client.state else [],
    }})
    return EXIT_OK


def cmd_artifact(args: argparse.Namespace) -> int:
    client = build_client(args)
    load_session(client, args)
    if _passthrough_guard(client, "artifact"):
        return EXIT_BLOCKED
    path = Path(args.file).expanduser()
    if not path.is_file():
        return _fail("artifact_missing", f"文件不存在：{path}", EXIT_USAGE)
    data = client.upload_artifact(args.case, path=path)
    emit({"ok": True, "command": "artifact", "data": data})
    return EXIT_OK


def cmd_check_out(args: argparse.Namespace) -> int:
    client = build_client(args)
    load_session(client, args)
    if _passthrough_guard(client, "check-out"):
        return EXIT_BLOCKED
    items = _items_from_json(getattr(args, "items", None))
    data = client.check_out(items, duration_ms=getattr(args, "duration", None) or 0,
                            reason=getattr(args, "reason", None) or "")
    emit({
        "ok": True,
        "command": "check-out",
        "data": {
            "acknowledged": data.get("acknowledged", True),
            "checkout_id": data.get("checkout_id"),
            "record_id": data.get("record_id"),
            "overall_result": data.get("overall_result"),
            "station_passed": data.get("station_passed"),
        },
    })
    return EXIT_OK


def cmd_ack(args: argparse.Namespace) -> int:
    client = build_client(args)
    if _passthrough_guard(client, "ack"):
        return EXIT_BLOCKED
    state = load_local_state(args)
    if state is not None:
        client.state = state
    ok = client.ack(sn=args.sn or None, checkout_id=args.checkout_id or None)
    emit({"ok": bool(ok), "command": "ack", "data": {"acknowledged": bool(ok)}})
    return EXIT_OK if ok else EXIT_BLOCKED


def cmd_sn_status(args: argparse.Namespace) -> int:
    """SN 登记状态（只读）：宿主据 registered 决定连测试服还是生产服。"""
    sn = (getattr(args, "sn", "") or "").strip()
    if not sn:
        return _fail("missing_args", "sn-status 需要 sn", EXIT_USAGE)
    registered = ate.sn_registered(args.url, args.key, sn, timeout=args.timeout)
    emit({"ok": True, "command": "sn-status", "data": {"sn": sn, "registered": bool(registered)}})
    return EXIT_OK


def cmd_status(args: argparse.Namespace) -> int:
    """聚合状态：本地会话 + 服务端持锁情况（一次调用判断能否继续）。"""
    client = build_client(args)
    state = None
    if client.state and client.state.session_id:
        state = client.state
    else:
        state = load_local_state(args)
        client.state = state
    if state is None:
        emit({"ok": True, "command": "status", "data": {"active": False}})
        return EXIT_OK
    data: Dict[str, Any] = {
        "active": True,
        "sn": state.sn,
        "station_id": state.station_id,
        "attempt": state.attempt,
        "session_id": state.session_id,
        "checkout_id": state.checkout_id,
        "completed_count": len(state.completed_case_ids or []),
        "completed_case_ids": list(state.completed_case_ids or []),
        "retry_case_ids": list(state.retry_case_ids or []),
        "pending_count": len(state.pending_items or []),
        "lost_lock": client.lost_lock,
    }
    try:
        beat = client.heartbeat()
        data.update({
            "holding_lock": beat.get("holding_lock"),
            "remaining_sec": beat.get("remaining_sec"),
            "lease_remaining_sec": beat.get("lease_remaining_sec"),
        })
    except ate.ApiError as exc:
        """ 会话已终结（已出站/被接管/不存在）：active=False，宿主应清理本地状态 """
        data.update({"active": False, "holding_lock": False, "code": exc.code})
    emit({"ok": True, "command": "status", "data": data})
    return EXIT_OK


def cmd_release(args: argparse.Namespace) -> int:
    client = build_client(args)
    load_session(client, args)
    if _passthrough_guard(client, "release"):
        return EXIT_BLOCKED
    data = client.release(reason=args.reason or "")
    emit({"ok": True, "command": "release", "data": data})
    return EXIT_OK


def cmd_state(args: argparse.Namespace) -> int:
    path = resolve_state_path(args)
    sn = (getattr(args, "sn", "") or "").strip()
    target = ate.state_path_for(path, sn)
    if target is None:
        return _fail("no_state", "断点路径无效", EXIT_USAGE)

    if args.clear:
        """ 目录模式不带 sn = 清空当前机台目录下全部断点（卸载/换批时一次性清除） """
        if not path.suffix and not sn:
            removed = 0
            for f in state_files(path):
                try:
                    f.unlink()
                    removed += 1
                except OSError:
                    pass
            emit({"ok": True, "command": "state",
                  "data": {"cleared": str(path), "removed": removed}})
            return EXIT_OK
        try:
            target.unlink()
        except OSError:
            pass
        emit({"ok": True, "command": "state", "data": {"cleared": str(target)}})
        return EXIT_OK

    if path.suffix or sn:
        """ 单文件模式 / 目录模式指定 SN：返回单条详情 """
        state = ate.SessionState.load(target)
        if state is None:
            emit({"ok": True, "command": "state", "data": {"exists": False, "path": str(target)}})
            return EXIT_OK
        emit({
            "ok": True,
            "command": "state",
            "data": {
                "exists": True,
                "path": str(target),
                "sn": state.sn,
                "session_id": state.session_id,
                "station_id": state.station_id,
                "attempt": state.attempt,
                "passthrough": state.passthrough,
                "checkout_id": state.checkout_id,
                "completed_case_ids": list(state.completed_case_ids or []),
                "retry_case_ids": list(state.retry_case_ids or []),
                "pending_count": len(state.pending_items or []),
            },
        })
        return EXIT_OK

    """ 目录模式未指定 SN：列出全部可续测断点（最近修改在前） """
    sessions: List[Dict[str, Any]] = []
    for f in state_files(path):
        state = ate.SessionState.load(f)
        if state is None or not state.session_id:
            continue
        sessions.append({
            "sn": state.sn,
            "session_id": state.session_id,
            "station_id": state.station_id,
            "attempt": state.attempt,
            "completed_case_ids": list(state.completed_case_ids or []),
            "retry_case_ids": list(state.retry_case_ids or []),
            "path": str(f),
        })
    emit({"ok": True, "command": "state", "data": {
        "exists": bool(sessions), "mode": "dir", "path": str(path), "sessions": sessions,
    }})
    return EXIT_OK


""" 常驻模式可路由的命令表 """
SERVE_COMMANDS = {
    "resolve": cmd_resolve,
    "case-list": cmd_case_list,
    "check-in": cmd_check_in,
    "heartbeat": cmd_heartbeat,
    "checkpoint": cmd_checkpoint,
    "artifact": cmd_artifact,
    "check-out": cmd_check_out,
    "ack": cmd_ack,
    "release": cmd_release,
    "status": cmd_status,
    "sn-status": cmd_sn_status,
    "state": cmd_state,
}

""" 请求字段 → 处理器参数（serve 用 JSON 覆盖全局参数） """
_SERVE_FIELDS = (
    "sn", "model", "fw", "case", "result", "duration", "values", "items",
    "reason", "checkout_id", "file", "client", "app", "timeout", "url",
)


""" serve 请求可能不携带的参数：给与子命令一致的安全默认值 """
_SERVE_DEFAULTS = {
    "sn": "", "model": "", "fw": "", "case": None, "result": "PASS",
    "duration": None, "values": None, "items": None, "reason": None,
    "checkout_id": None, "file": None, "no_resume": False, "clear": False,
    "no_heartbeat": False,
}


def _serve_namespace(req: Dict[str, Any], base: argparse.Namespace) -> argparse.Namespace:
    ns = argparse.Namespace(**vars(base))
    for key, value in _SERVE_DEFAULTS.items():
        if not hasattr(ns, key):
            setattr(ns, key, value)
    ns.no_resume = bool(req.get("no_resume", False))
    ns.clear = bool(req.get("clear", False))
    for key in _SERVE_FIELDS:
        if key in req and req[key] is not None:
            setattr(ns, key, req[key])
    return ns


def run_server(args: argparse.Namespace) -> int:
    """常驻模式：stdin 每行一个 JSON 请求，stdout 每行一个 JSON 响应（含 id/exit）。

    好处：进程只起一次（省掉每次 ~170ms 的启动开销），会话、心跳线程、连接全部常驻；
    适合"高频上报但不想写 HTTP"的宿主程序。协议：
        {"id": 1, "cmd": "check-in", "sn": "X", "model": "Y", "fw": "V"}
        {"id": 2, "cmd": "checkpoint", "case": "cal_dc", "result": "PASS"}
        {"id": 3, "cmd": "check-out"}
        {"cmd": "quit"}
    """
    client = build_client(args)
    setattr(args, "_client", client)

    def _on_lost_lock(reason: str) -> None:
        """心跳线程判定失锁时**主动推送**事件（不等宿主下一次请求）——宿主据此立即停机。"""
        _write_line({
            "event": "lock_lost",
            "code": "lock_invalid",
            "message": reason,
            "exit": EXIT_LOCK_LOST,
        })

    client.on_lost_lock = _on_lost_lock
    state_path = resolve_state_path(args)
    ready: Dict[str, Any] = {"ready": True, "process_ready": True,
                             "state": str(state_path), "commands": sorted(SERVE_COMMANDS)}
    """ 目录模式可能有多个 SN 的断点：报最近一个 + 全部 SN，宿主据此决定续测哪个 """
    leftovers = []
    for f in state_files(state_path):
        leftover = ate.SessionState.load(f)
        if leftover is not None and leftover.session_id:
            leftovers.append(leftover)
    if leftovers:
        ready.update({"resumable": True, "sn": leftovers[0].sn,
                      "station_id": leftovers[0].station_id,
                      "resumable_sn": [s.sn for s in leftovers]})

    """ 就绪 = 进程就绪「且」服务端可达且自检通过；探测失败即 fail-fast（退出码 12），
    由 Supervisor 决定重启/报警——CLI 不做等待与重探。 """
    reachable, status = probe_server(client, PROBE_TIMEOUT_SEC)

    healthy = reachable and status < 500
    ready["server_reachable"] = reachable
    ready["server_healthy"] = healthy
    if not healthy:
        ready["ready"] = False
        ready["hint"] = (
            "服务端不可达：进程退出（退出码 12），请检查服务端与网络后重启 CLI"
            if not reachable else
            f"服务端可达但自检未通过（HTTP {status}）：进程退出（退出码 12），请检查服务端状态"
        )
    emit({"ok": True, "command": "serve", "data": ready})

    if not healthy:
        """ fail-fast：没有服务对象就退出，不留"活着但干不了活"的哑进程 """
        log("server unreachable/unhealthy (HTTP %s): exit %d" % (status, EXIT_NETWORK))
        client.stop_heartbeat()
        return EXIT_NETWORK

    clean_quit = False        # True = 主动 quit（不触发兜底释放）
    stop_event = threading.Event()
    inbox = queue.Queue()

    def _pump_stdin() -> None:
        """独立线程读 stdin，主线程用带超时的 queue.get()。
        主线程直接阻塞在 stdin 的 C 层 read 上时（stdin 是宿主管道），
        Ctrl+C 往往要等到有数据才被处理——表现为"按了没反应"。"""
        try:
            for raw in sys.stdin:
                inbox.put(raw)
        finally:
            inbox.put(None)

    def _on_signal(signum, frame) -> None:
        stop_event.set()

    for _sig in (getattr(signal, "SIGINT", None), getattr(signal, "SIGTERM", None),
                 getattr(signal, "SIGBREAK", None)):
        if _sig is not None:
            try:
                signal.signal(_sig, _on_signal)
            except (ValueError, OSError):
                pass

    threading.Thread(target=_pump_stdin, name="ate-cli-stdin", daemon=True).start()

    interrupted_by_keyboard = False
    try:
        while not stop_event.is_set():
            try:
                raw = inbox.get(timeout=0.5)
            except queue.Empty:
                continue
            if raw is None:
                break
            line = raw.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except ValueError as exc:
                emit({"ok": False, "code": "invalid_json", "message": str(exc), "exit": EXIT_USAGE})
                continue
            if not isinstance(req, dict):
                emit({"ok": False, "code": "invalid_request", "message": "每行必须是一个 JSON 对象", "exit": EXIT_USAGE})
                continue
            cmd = str(req.get("cmd") or req.get("command") or "").strip().lower()
            rid = req.get("id")
            if cmd in ("quit", "exit"):
                release = bool(req.get("release", False))
                has_session = bool(client.state and client.state.session_id)
                released = False
                if release and has_session:
                    try:
                        client.release(reason=str(req.get("reason") or "cli quit"))
                        released = True
                    except ate.ApiError as exc:
                        log(f"quit release failed: {exc}")
                client.stop_heartbeat()   # 优雅停止：先停心跳再退出
                payload: Dict[str, Any] = {"ok": True, "id": rid, "command": cmd, "exit": EXIT_OK,
                                           "data": {"active_session": bool(has_session and not released),
                                                    "released": released}}
                if has_session and not released:
                    payload["data"]["hint"] = "会话未出站：锁将在超时后失效；建议发送 {\"cmd\":\"quit\",\"release\":true} 或先 check-out"
                emit(payload)
                clean_quit = True
                break
            if cmd in ("", "ping"):
                emit({"ok": True, "id": rid, "command": "ping", "exit": EXIT_OK})
                continue
            handler = SERVE_COMMANDS.get(cmd)
            if handler is None:
                emit({
                    "ok": False, "id": rid, "code": "unknown_command", "message": cmd,
                    "data": {"commands": sorted(SERVE_COMMANDS)}, "exit": EXIT_USAGE,
                })
                continue
            buf: List[Dict[str, Any]] = []
            _SINK["buf"] = buf
            code = EXIT_OK
            try:
                code = int(handler(_serve_namespace(req, args)) or EXIT_OK)
            except SystemExit as exc:
                code = int(exc.code or EXIT_ERROR) if isinstance(exc.code, int) else EXIT_ERROR
            except ate.ApiError as exc:
                emit({
                    "ok": False, "status": exc.status, "code": exc.code, "message": str(exc),
                    "data": exc.data,
                })
                code = EXIT_NETWORK if exc.is_network else (EXIT_LOCK_LOST if exc.is_lock_invalid else (int(exc.exit_code) or EXIT_BLOCKED))
            except Exception as exc:
                log(f"serve handler error: {exc.__class__.__name__}: {exc}")
                emit({"ok": False, "code": "cli_error", "message": str(exc), "data": {}})
                code = EXIT_ERROR
            finally:
                _SINK["buf"] = None
            if not buf:
                buf.append({"ok": code == EXIT_OK, "command": cmd, "data": {}})
            for payload in buf:
                payload.setdefault("id", rid)
                payload["exit"] = code
                if client.lost_lock:
                    payload["lock_lost"] = True   # 锁已被接管：宿主必须停止后续流程
                emit(payload)
    except KeyboardInterrupt:
        """ 控制台 Ctrl+C：主线程在 queue.get() 上，中断可即时送达；
        统一走下面的收尾（释放会话 + 退出码 130），不留僵尸锁 """
        stop_event.set()
        interrupted_by_keyboard = True

    """ 异常退出兜底（stdin 关闭 / Ctrl+C / SIGTERM）：释放会话，避免僵尸锁。
    主动 quit 不走这里——quit 默认保留会话并已提示，是否释放由宿主决定。 """
    signalled = stop_event.is_set() or interrupted_by_keyboard
    if not clean_quit and client.state and client.state.session_id:
        try:
            client.release(reason="cli interrupted" if signalled else "cli stdin closed")
            _write_line({
                "event": "released_on_signal" if signalled else "released_on_eof",
                "sn": client.state.sn,
                "exit": EXIT_SIGINT if signalled else EXIT_OK,
            })
        except Exception as exc:
            log(f"release on exit failed: {exc}")
    client.stop_heartbeat()
    if signalled:
        log("interrupted (Ctrl+C/SIGTERM): 会话已释放，退出码 130")
        return EXIT_SIGINT
    return EXIT_OK


def resolve_client_id(args: argparse.Namespace) -> str:
    """机台编号 = <电脑名>-<工位>，工位只来自 --station。

    不传工位时只用电脑名（调试场景）。已经带电脑名前缀的值保持原样，
    避免误填完整编号时拼成 <电脑名>-<电脑名>-xxx。
    """
    host = str(ate.CLIENT_ID or "").strip()
    station = (getattr(args, "station", "") or "").strip()
    if not station:
        return host
    if station == host or station.startswith(host + "-"):
        return station
    return f"{host}-{station}" if host else station


def default_state_root() -> Path:
    """自动断点根目录：当前运行目录下的 .state。

    所有断点集中在这一处，删除该目录即清除全部；宿主要保证启动 cwd 固定
    （快捷方式/服务配置里指定「起始位置」），否则换目录会看不到旧断点。
    """
    return Path.cwd() / ".state"


def resolve_state_path(args: argparse.Namespace) -> Path:
    """断点路径：--state（或 ATE_STATE_FILE）> 自动 <根>/<机台编号>。

    带后缀 = 单文件（单 SN 独占）；无后缀 = 目录，由 SDK 按 SN 分文件。
    """
    explicit = (getattr(args, "state", "") or "").strip()
    if explicit:
        return Path(explicit).expanduser()
    return default_state_root() / resolve_client_id(args)


def state_files(path: Path) -> List[Path]:
    """该路径下的断点文件：单文件原样；目录取全部 .ate_state_*.json（最近修改在前）。"""
    if path.suffix:
        return [path] if path.is_file() else []
    if not path.is_dir():
        return []
    return sorted(path.glob(".ate_state_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)


def build_parser() -> argparse.ArgumentParser:
    """只保留全局连接参数——没有子命令，启动即常驻。"""
    parser = argparse.ArgumentParser(
        prog="ate-cli",
        description="ATE 常驻接入：stdin 每行一个 JSON 请求，stdout 每行一个 JSON 响应",
    )
    parser.add_argument("--url", default=os.getenv("ATE_URL", ate.ATE_URL), help="服务端地址（env ATE_URL）")
    parser.add_argument("--key", default=os.getenv("ATE_API_KEY", ate.ATE_KEY),
                        help="X-API-Key（建议走 env ATE_API_KEY，命令行会暴露在进程列表）")
    parser.add_argument("--station", default="",
                        help="工位，机台编号自动为 <电脑名>-<工位>；不传则只用电脑名")
    parser.add_argument("--app", default=os.getenv("ATE_APP_VERSION", ate.APP_VERSION),
                        help="上位机版本（env ATE_APP_VERSION）")
    parser.add_argument("--state", default=os.getenv("ATE_STATE_FILE", ""),
                        help="断点目录或 .json 文件；不传则自动用当前运行目录下 "
                             ".state/<机台编号>（env ATE_STATE_FILE）")
    parser.add_argument("--timeout", type=float, default=ate.DEFAULT_TIMEOUT, help="单次请求超时（秒）")
    parser.add_argument("--version", action="version", version=f"ate-cli {CLI_VERSION}")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return run_server(args)
    except KeyboardInterrupt:
        log("interrupted (Ctrl+C): 已中止")
        return EXIT_SIGINT
    except Exception as exc:
        log(f"unexpected error: {exc.__class__.__name__}: {exc}")
        return _fail("cli_error", str(exc))


if __name__ == "__main__":
    sys.exit(main())

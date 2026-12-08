"""MES 上传传输层：multipart 上传产物 PDF。

字段名与份数由插件产物（mes_field）声明，本模块不做任何产品解释；
URL 由报告规则配置并必传，规则未配置时由调用方跳过。"""

import json
import re

import httpx

from ...logging import get_logger

logger = get_logger("report.mes")

_MSG_LIMIT = 200
_TAG = re.compile(r"<[^>]+>")
_SPACE = re.compile(r"\s+")


def _brief(resp: httpx.Response) -> str:
    """失败响应入库摘要：状态码 + content-type + 可打印片段。

    PostgreSQL 的 UTF8 文本列不接受 0x00（SQLSTATE 22021），且 HTML 标签与
    控制字符对排查无价值：库里只留短摘要，完整响应体只写日志。
    """
    ctype = (resp.headers.get("content-type") or "unknown").split(";")[0].strip()
    raw = resp.content[:2000].decode("utf-8", "replace")
    raw = _SPACE.sub(" ", _TAG.sub(" ", raw))
    raw = "".join(" " if ch < " " else ch for ch in raw)
    brief = _SPACE.sub(" ", raw).strip()[:_MSG_LIMIT]
    return f"HTTP {resp.status_code} ({ctype}) {brief}".strip()


def _clean(text, limit: int = _MSG_LIMIT) -> str:
    """任意文本入库前的清洗：控制字符（含 NUL）转空格后压空白截断。"""
    s = "" if text is None else str(text)
    s = "".join(" " if ch < " " else ch for ch in s)
    return _SPACE.sub(" ", s).strip()[:limit]

def upload_mes(files: dict, sn: str, url: str) -> tuple:
    """按 {字段名: 本地 PDF 路径} 上传到 url（必传，规则未配置时调用方跳过）。"""
    try:
        with httpx.Client(timeout=300) as client:
            resp = client.post(
                url,
                data={"sn": sn},
                files={
                    name: (path.name, path.read_bytes(), "application/octet-stream")
                    for name, path in files.items()
                },
            )
        text = resp.text
        if resp.status_code >= 400:
            brief = _brief(resp)
            logger.warning("MES 上传失败 %s %s -> %s", sn, url, brief)
            return False, brief
        try:
            body = json.loads(text)
        except (ValueError, TypeError):
            logger.warning("MES 上传响应非 JSON %s %s -> %r", sn, url, resp.content[:500])
            return False, f"invalid response: {_clean(text)}"
        success = body.get("success")
        if isinstance(success, bool):
            ok = success
        elif isinstance(success, str):
            ok = success.strip().lower() == "true"
        else:
            ok = False
        msg = _clean(body.get("message") or text)
        if not ok:
            logger.warning("MES 上传被拒 %s %s -> %s", sn, url, msg)
        return ok, msg
    except Exception as exc:
        logger.warning("MES 上传失败：%s", exc)
        return False, _clean(exc)


def void_mes(sn: str, url: str) -> tuple:
    """按 SN 作废 MES 侧报告副本（POST，sn 走 query；url 必传，调用方保证已配置）。"""
    try:
        with httpx.Client(timeout=10) as client:
            resp = client.post(url, params={"sn": sn})
        text = resp.text
        if resp.status_code >= 400:
            brief = _brief(resp)
            logger.warning("MES 作废失败 %s %s -> %s", sn, url, brief)
            return False, brief
        try:
            body = json.loads(text)
        except (ValueError, TypeError):
            logger.warning("MES 作废响应非 JSON %s %s -> %r", sn, url, resp.content[:500])
            return False, f"invalid response: {_clean(text)}"
        success = body.get("success")
        if isinstance(success, bool):
            ok = success
        elif isinstance(success, str):
            ok = success.strip().lower() == "true"
        else:
            ok = False
        msg = _clean(body.get("message") or text)
        if not ok:
            logger.warning("MES 作废被拒 %s %s -> %s", sn, url, msg)
        return ok, msg
    except Exception as exc:
        logger.warning("MES 作废失败：%s", exc)
        return False, _clean(exc)

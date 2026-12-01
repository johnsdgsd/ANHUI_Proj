# -*- coding: utf-8 -*-
"""服务 License 启动校验与每日 02:00 复检。

流程：
  1. base_am_0001(id=license) 取授权码
  2. base_am_0001(id=licenseIv) 取 SM4 IV
  3. SM4-CBC/PKCS7 解密，得到 JSON：databaseId / issueTime / expireTime / regionCode
  4. 校验 JSON 结构（字段齐全，允许空值，不做独立签名）
  5. query_database_id 取 DBID，必须与 databaseId 一致
  6. query_database_time 取数据库时间，必须满足 issueTime <= DBTIME <= expireTime
  7. 每天 02:00 复检

失败策略：任何一步失败（包括第一次查询）→ 打印日志 → os._exit(退出码)。
"""
import base64
import json
import logging
import os
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

import requests

from backend.config.config import API_CONFIG

logger = logging.getLogger("backend.license")

# 中国无夏令时，固定 UTC+8，避免 Windows 上额外依赖 tzdata。
TZ = timezone(timedelta(hours=8), name="Asia/Shanghai")
DEFAULT_SM4_KEY = "4940939c372144da8796ab7b4ae83bdc"
REQUIRED_FIELDS = ("databaseId", "issueTime", "expireTime", "regionCode")
_session = requests.Session()
_daily_lock = threading.Lock()
_daily_started = False


class LicenseError(RuntimeError):
    """License 校验失败。"""


def _env(name, default=None):
    value = os.environ.get(name)
    return default if value is None or value == "" else value


def license_check_enabled():
    return str(_env("LICENSE_CHECK_ENABLED", "1")).strip().lower() not in ("0", "false", "no", "off")


def _http_timeout():
    try:
        return float(_env("LICENSE_HTTP_TIMEOUT", "10"))
    except ValueError:
        return 10.0


def _exit_code():
    try:
        return int(_env("LICENSE_EXIT_CODE", "1"))
    except ValueError:
        return 1


def _row_get(row, *names):
    """从 dict 中按不区分大小写的键取值。"""
    if not isinstance(row, dict):
        return None
    lower = {str(k).lower(): v for k, v in row.items()}
    for name in names:
        if name.lower() in lower:
            return lower[name.lower()]
    return None


def _exec_sql(sql_id, params=None):
    """通过中间件执行 DS_SQL，返回 list[dict]。"""
    url = (f"http://{API_CONFIG['database']['host']}:"
           f"{API_CONFIG['database']['port']}/exec/{sql_id}")
    try:
        resp = _session.post(url, json=params or {}, timeout=_http_timeout())
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        raise LicenseError(f"调用 {sql_id} 失败: {exc}") from exc

    if isinstance(data, dict):
        for key in ("data", "rows", "result"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
            if isinstance(data.get(key), dict):
                data = [data[key]]
                break
        else:
            data = [data]
    if not isinstance(data, list) or not data:
        raise LicenseError(f"{sql_id} 返回空数据")
    return data


def _get_config_value(config_id):
    rows = _exec_sql("base_am_0001", {"id": config_id})
    for row in rows:
        rid = _row_get(row, "ID", "id")
        if rid is not None and str(rid).strip() == config_id:
            value = _row_get(row, "CONFIG_VALUE", "configValue", "config_value")
            if value is None or str(value).strip() == "":
                raise LicenseError(f"配置 {config_id} 的 CONFIG_VALUE 为空")
            return str(value).strip()
    raise LicenseError(f"未查询到配置 {config_id}")


def _get_database_id():
    rows = _exec_sql("query_database_id", {})
    value = _row_get(rows[0], "DBID", "dbid")
    if value is None or str(value).strip() == "":
        raise LicenseError("query_database_id 返回空 DBID")
    return str(value).strip()


def _parse_time(value, field_name):
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise LicenseError(f"{field_name} 为空")
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            raise LicenseError(f"{field_name} 时间格式无法解析: {text}") from None
    else:
        raise LicenseError(f"{field_name} 不是时间: {value!r}")

    if dt.tzinfo is None:
        return dt.replace(tzinfo=TZ)
    return dt.astimezone(TZ)


def _get_database_time():
    rows = _exec_sql("query_database_time", {})
    value = _row_get(rows[0], "DBTIME", "dbtime")
    if value is None:
        raise LicenseError("query_database_time 返回空 DBTIME")
    return _parse_time(value, "DBTIME")


def _sm4_key():
    raw = str(_env("LICENSE_SM4_KEY", DEFAULT_SM4_KEY)).strip()
    try:
        key = bytes.fromhex(raw)
    except ValueError:
        key = raw.encode("utf-8")
    if len(key) != 16:
        raise LicenseError("LICENSE_SM4_KEY 必须是 16 字节（32 位 Hex 或 16 位原文）")
    return key


def _decrypt_license(license_hex, iv_hex):
    try:
        cipher = bytes.fromhex(str(license_hex).strip())
        iv = bytes.fromhex(str(iv_hex).strip())
    except ValueError as exc:
        raise LicenseError(f"license/licenseIv 不是合法 Hex: {exc}") from exc
    if len(iv) != 16:
        raise LicenseError(f"licenseIv 必须是 16 字节，实际 {len(iv)}")

    try:
        import pysm4
    except ImportError as exc:
        raise LicenseError("未安装 pysm4，请先安装 pysm4==0.7.2") from exc

    cipher_b64 = base64.b64encode(cipher).decode("ascii")
    try:
        plain = pysm4.decrypt_cbc(cipher_b64, _sm4_key(), iv)
    except Exception as exc:
        raise LicenseError(f"SM4 解密失败: {exc}") from exc
    if isinstance(plain, bytes):
        plain = plain.decode("utf-8")
    return plain


def validate_license():
    """执行一次完整校验；失败抛 LicenseError。"""
    license_hex = _env("LICENSE_CODE_OVERRIDE") or _get_config_value("license")
    iv_hex = _env("LICENSE_IV_OVERRIDE") or _get_config_value("licenseIv")

    plain = _decrypt_license(license_hex, iv_hex)
    try:
        data = json.loads(plain)
    except json.JSONDecodeError as exc:
        raise LicenseError(f"License 解密后不是合法 JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise LicenseError("License 解密后不是 JSON object")

    missing = [field for field in REQUIRED_FIELDS if field not in data]
    if missing:
        raise LicenseError(f"License 缺少字段: {', '.join(missing)}")

    db_id = _get_database_id()
    license_db_id = str(data.get("databaseId") or "").strip()
    if not license_db_id:
        raise LicenseError("License.databaseId 为空")
    if license_db_id != db_id:
        raise LicenseError(f"databaseId 不匹配: license={license_db_id}, db={db_id}")

    db_time = _get_database_time()
    issue_time = _parse_time(data.get("issueTime"), "issueTime")
    expire_time = _parse_time(data.get("expireTime"), "expireTime")
    if db_time < issue_time:
        raise LicenseError(
            f"数据库时间 {db_time.isoformat()} 早于签发时间 {issue_time.isoformat()}")
    if db_time > expire_time:
        raise LicenseError(
            f"数据库时间 {db_time.isoformat()} 晚于到期时间 {expire_time.isoformat()}")

    logger.info(
        "License 有效: databaseId=%s, issue=%s, expire=%s, region=%s",
        license_db_id, issue_time.isoformat(), expire_time.isoformat(),
        data.get("regionCode"),
    )
    return data


def validate_license_or_exit(stage="startup"):
    """失败时打印日志并直接退出进程。"""
    if not license_check_enabled():
        logger.warning("License 校验已通过 LICENSE_CHECK_ENABLED=0 关闭（%s）", stage)
        return None
    try:
        return validate_license()
    except Exception as exc:
        logger.error("License %s 校验失败: %s", stage, exc)
        for handler in logging.getLogger().handlers:
            try:
                handler.flush()
            except Exception:
                pass
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(_exit_code())


def _parse_check_time(value):
    text = str(value).strip()
    try:
        hour, minute = [int(part) for part in text.split(":")[:2]]
    except Exception:
        raise LicenseError(f"LICENSE_CHECK_TIME 格式错误: {value}") from None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise LicenseError(f"LICENSE_CHECK_TIME 越界: {value}")
    return hour, minute


def _next_check_at(now=None):
    hour, minute = _parse_check_time(_env("LICENSE_CHECK_TIME", "02:00"))
    now = now or datetime.now(TZ)
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return target


def _daily_loop():
    while True:
        try:
            target = _next_check_at()
            while True:
                remaining = (target - datetime.now(TZ)).total_seconds()
                if remaining <= 0:
                    break
                time.sleep(min(remaining, 300))
            validate_license_or_exit("daily")
        except Exception as exc:
            logger.error("License 每日校验线程异常: %s", exc)
            sys.stdout.flush()
            sys.stderr.flush()
            os._exit(_exit_code())


def start_daily_check():
    """启动每日 02:00 复检线程；只启动一次。"""
    global _daily_started
    if not license_check_enabled():
        return
    with _daily_lock:
        if _daily_started:
            return
        _daily_started = True
    try:
        _parse_check_time(_env("LICENSE_CHECK_TIME", "02:00"))
    except Exception as exc:
        logger.error("License 每日校验配置错误: %s", exc)
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(_exit_code())
        return
    thread = threading.Thread(
        target=_daily_loop, name="license-daily-check", daemon=True)
    thread.start()
    logger.info("License 每日校验线程已启动（%s）", _env("LICENSE_CHECK_TIME", "02:00"))

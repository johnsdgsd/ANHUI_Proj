# -*- coding: utf-8 -*-
"""license_guard 单元测试。

运行（项目根目录）：
  D:/WYJ/Anaconda/Anaconda3/envs/NARI(ANHUI)/python.exe -m unittest backend.api.test_license_guard -v
"""
import base64
import json
import os
import unittest
from datetime import datetime, timedelta
from unittest import mock

import pysm4

from backend.api import license_guard as lg

KEY_HEX = "0123456789abcdef0123456789abcdef"
IV_HEX = "abcdef0123456789abcdef0123456789"
PAYLOAD = {
    "databaseId": "123456",
    "issueTime": "2026-12-01 00:00:00",
    "expireTime": "2026-12-30 00:00:00",
    "regionCode": "32001",
}


def seal(payload, key_hex=KEY_HEX, iv_hex=IV_HEX):
    plain = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    b64 = pysm4.encrypt_cbc(plain, bytes.fromhex(key_hex), bytes.fromhex(iv_hex))
    return base64.b64decode(b64).hex()


class LicenseGuardTest(unittest.TestCase):
    def setUp(self):
        self.license_hex = seal(PAYLOAD)
        self.env = mock.patch.dict(os.environ, {
            "LICENSE_CHECK_ENABLED": "1",
            "LICENSE_SM4_KEY": KEY_HEX,
            "LICENSE_IV_OVERRIDE": IV_HEX,
            "LICENSE_CODE_OVERRIDE": self.license_hex,
            "LICENSE_CHECK_TIME": "02:00",
        }, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)

    def _patch_db(self, dbid="123456", db_time=None):
        db_time = db_time or datetime(2026, 12, 15, 12, 0, 0, tzinfo=lg.TZ)
        p1 = mock.patch.object(lg, "_get_database_id", return_value=dbid)
        p2 = mock.patch.object(lg, "_get_database_time", return_value=db_time)
        p1.start()
        p2.start()
        self.addCleanup(p1.stop)
        self.addCleanup(p2.stop)

    def test_valid_license(self):
        self._patch_db()
        data = lg.validate_license()
        self.assertEqual(data["databaseId"], "123456")
        self.assertEqual(data["regionCode"], "32001")

    def test_empty_region_code_is_allowed(self):
        payload = dict(PAYLOAD, regionCode="")
        os.environ["LICENSE_CODE_OVERRIDE"] = seal(payload)
        self._patch_db()
        self.assertEqual(lg.validate_license()["regionCode"], "")

    def test_missing_field(self):
        payload = dict(PAYLOAD)
        payload.pop("regionCode")
        os.environ["LICENSE_CODE_OVERRIDE"] = seal(payload)
        self._patch_db()
        with self.assertRaisesRegex(lg.LicenseError, "缺少字段"):
            lg.validate_license()

    def test_not_json(self):
        os.environ["LICENSE_CODE_OVERRIDE"] = seal_raw(b"not-json")
        self._patch_db()
        with self.assertRaisesRegex(lg.LicenseError, "不是合法 JSON"):
            lg.validate_license()

    def test_database_id_mismatch(self):
        self._patch_db(dbid="999999")
        with self.assertRaisesRegex(lg.LicenseError, "databaseId 不匹配"):
            lg.validate_license()

    def test_database_time_before_issue(self):
        self._patch_db(db_time=datetime(2026, 11, 30, 23, 59, 59, tzinfo=lg.TZ))
        with self.assertRaisesRegex(lg.LicenseError, "早于签发时间"):
            lg.validate_license()

    def test_database_time_after_expire(self):
        self._patch_db(db_time=datetime(2026, 12, 30, 0, 0, 1, tzinfo=lg.TZ))
        with self.assertRaisesRegex(lg.LicenseError, "晚于到期时间"):
            lg.validate_license()

    def test_first_query_failure(self):
        os.environ.pop("LICENSE_CODE_OVERRIDE", None)
        with mock.patch.object(lg, "_get_config_value",
                               side_effect=lg.LicenseError("连接失败")):
            with self.assertRaisesRegex(lg.LicenseError, "连接失败"):
                lg.validate_license()

    def test_invalid_iv_length(self):
        os.environ["LICENSE_IV_OVERRIDE"] = "00"
        self._patch_db()
        with self.assertRaisesRegex(lg.LicenseError, "16 字节"):
            lg.validate_license()

    def test_exit_on_any_failure(self):
        with mock.patch.object(lg, "validate_license",
                               side_effect=lg.LicenseError("boom")), \
                mock.patch.object(lg.os, "_exit") as exit_mock:
            lg.validate_license_or_exit("startup")
        exit_mock.assert_called_once_with(1)

    def test_disabled_skips_check(self):
        os.environ["LICENSE_CHECK_ENABLED"] = "0"
        with mock.patch.object(lg, "validate_license") as validate_mock:
            self.assertIsNone(lg.validate_license_or_exit("startup"))
        validate_mock.assert_not_called()

    def test_next_check_time(self):
        early = datetime(2026, 12, 1, 1, 0, 0, tzinfo=lg.TZ)
        late = datetime(2026, 12, 1, 3, 0, 0, tzinfo=lg.TZ)
        self.assertEqual(lg._next_check_at(early),
                         datetime(2026, 12, 1, 2, 0, 0, tzinfo=lg.TZ))
        self.assertEqual(lg._next_check_at(late),
                         datetime(2026, 12, 2, 2, 0, 0, tzinfo=lg.TZ))

    def test_daily_thread_starts_once(self):
        with mock.patch.object(lg, "_daily_started", False), \
                mock.patch.object(lg.threading, "Thread") as thread_mock:
            lg.start_daily_check()
            lg.start_daily_check()
        self.assertEqual(thread_mock.call_count, 1)
        thread_mock.return_value.start.assert_called_once()

    def test_invalid_check_time_exits(self):
        os.environ["LICENSE_CHECK_TIME"] = "25:99"
        with mock.patch.object(lg, "_daily_started", False), \
                mock.patch.object(lg.threading, "Thread") as thread_mock, \
                mock.patch.object(lg.os, "_exit") as exit_mock:
            lg.start_daily_check()
        exit_mock.assert_called_once_with(1)
        thread_mock.assert_not_called()

    def test_exec_sql_accepts_wrapped_list(self):
        class Resp:
            def raise_for_status(self):
                pass

            def json(self):
                return {"data": [{"ID": "license", "CONFIG_VALUE": "abc"}]}

        with mock.patch.object(lg._session, "post", return_value=Resp()):
            rows = lg._exec_sql("base_am_0001", {"id": "license"})
        self.assertEqual(rows[0]["CONFIG_VALUE"], "abc")

    def test_exec_sql_accepts_wrapped_dict(self):
        class Resp:
            def raise_for_status(self):
                pass

            def json(self):
                return {"data": {"DBID": "123456"}}

        with mock.patch.object(lg._session, "post", return_value=Resp()):
            rows = lg._exec_sql("query_database_id", {})
        self.assertEqual(rows[0]["DBID"], "123456")

    def test_exec_sql_empty_is_error(self):
        class Resp:
            def raise_for_status(self):
                pass

            def json(self):
                return []

        with mock.patch.object(lg._session, "post", return_value=Resp()):
            with self.assertRaisesRegex(lg.LicenseError, "返回空数据"):
                lg._exec_sql("query_database_id", {})


def seal_raw(raw, key_hex=KEY_HEX, iv_hex=IV_HEX):
    b64 = pysm4.encrypt_cbc(raw, bytes.fromhex(key_hex), bytes.fromhex(iv_hex))
    return base64.b64decode(b64).hex()


if __name__ == "__main__":
    unittest.main()

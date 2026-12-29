#!/usr/bin/env python3
"""Xingchi daily check-in runner with strict status readback."""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import requests


VERSION = "1.2.0"
PROVIDER = "xingchi"
API_BASE = "https://api.xingchiapi.com"
CHECKIN_PATH = "/api/v1/user/checkin"
LOTTERY_PATH = "/api/v1/lottery"
LOTTERY_DRAW_PATH = "/api/v1/lottery/draw"
BLIND_BOX_PATH = "/api/v1/lottery/blind-box"
BLIND_BOX_OPEN_PATH = "/api/v1/lottery/blind-box/open"
AFFILIATE_PATH = "/api/v1/user/aff"
AFFILIATE_TRANSFER_PATH = "/api/v1/user/aff/transfer"
WELFARE_PATH = "/api/v1/user/welfare"
PROFILE_PATH = "/api/v1/user/profile"
REFRESH_PATH = "/api/v1/auth/refresh"
DEFAULT_TASKS = ("checkin", "lottery", "blindbox", "affiliate", "welfare")
TASKS_ENV = "XINGCHI_TASKS"
SKIP_TASKS_ENV = "XINGCHI_SKIP_TASKS"
MAX_TASK_LOOPS_ENV = "XINGCHI_MAX_TASK_LOOPS"
DEFAULT_MAX_TASK_LOOPS = 50

TOKENS_ENV = "XINGCHI_TOKENS"
TOKEN_ENV = "XINGCHI_TOKEN"
ACCOUNT_FILE_ENV = "XINGCHI_ACCOUNT_FILE"
API_BASE_ENV = "XINGCHI_API_BASE"
PROXY_ENV = "XINGCHI_PROXY"
WAIT_ENV = "XINGCHI_WAIT_SECONDS"
DEFAULT_ACCOUNT_FILE = "xingchi_accounts.txt"

DEFAULT_TIMEOUT = 20.0
DEFAULT_WAIT_SECONDS = 0.5
SUCCESS_STATUSES = {"CLAIMED", "ALREADY", "QUERY", "INACTIVE", "SKIPPED"}
PHONE_PATTERN = re.compile(r"(?<!\d)(?:\+?86[- ]?)?(1[3-9]\d{9})(?!\d)")


class XingchiError(Exception):
    """Base class for controlled Xingchi errors."""


class ConfigError(XingchiError):
    """Account or command configuration is invalid."""


class SessionExpired(XingchiError):
    """The panel token is no longer accepted."""


class APIError(XingchiError):
    """The service returned an HTTP, JSON, or business error."""

    def __init__(self, message: str, *, status: int = 0, code: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.code = code


@dataclass(frozen=True)
class Account:
    name: str
    token: str
    refresh: str = ""

    @property
    def label(self) -> str:
        return redact_phone(self.name or "Xingchi-%s" % mask_secret(self.token, keep=4))


@dataclass
class CheckinStatus:
    enabled: bool
    claimed_today: bool
    amount: Optional[Decimal] = None
    total_count: Optional[Decimal] = None
    total_amount: Optional[Decimal] = None
    next_claim_at: str = ""


@dataclass
class RunResult:
    index: int
    label: str
    status: str
    message: str
    http_status: int = 0
    amount: Optional[Decimal] = None
    total_count: Optional[Decimal] = None
    total_amount: Optional[Decimal] = None
    next_claim_at: str = ""
    detail_lines: List[str] = field(default_factory=list)
    tasks: List[Dict[str, Any]] = field(default_factory=list)
    reward_total: Optional[Decimal] = None

    @property
    def ok(self) -> bool:
        return self.status in SUCCESS_STATUSES

    def as_dict(self) -> Dict[str, Any]:
        return {
            "type": "account",
            "provider": PROVIDER,
            "index": self.index,
            "label": self.label,
            "status": self.status,
            "ok": self.ok,
            "message": self.message,
            "http_status": self.http_status,
            "amount": format_decimal(self.amount),
            "total_count": format_decimal(self.total_count),
            "total_amount": format_decimal(self.total_amount),
            "next_claim_at": self.next_claim_at,
            "details": list(self.detail_lines),
            "tasks": list(self.tasks),
            "reward_total": format_decimal(self.reward_total),
        }


def emit(payload: Dict[str, Any]) -> None:
    print(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str),
        flush=True,
    )


def env_text(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def redact_phone(text: str) -> str:
    def replace(match: re.Match[str]) -> str:
        phone = match.group(1)
        return "%s****%s" % (phone[:3], phone[-4:])

    return PHONE_PATTERN.sub(replace, str(text or ""))


def mask_secret(value: Any, keep: int = 4) -> str:
    text = str(value or "").strip()
    if not text:
        return "-"
    if len(text) <= keep + 4:
        return "****"
    return "%s****%s" % (text[:keep], text[-4:])


def sanitize_message(message: Any, account: Optional[Account] = None) -> str:
    text = str(message or "").replace("\r", " ").replace("\n", " ").strip()
    if account is not None and account.token:
        text = text.replace(account.token, "[redacted-token]")
    for name in (
        "PUSHPLUS_TOKEN",
        "BARK_URL",
        "WECOM_WEBHOOK",
        "DINGTALK_WEBHOOK",
        "GENERIC_WEBHOOK_URL",
        PROXY_ENV,
    ):
        value = env_text(name)
        if value:
            text = text.replace(value, "[redacted-%s]" % name.lower())
    return redact_phone(text)[:800]


def parse_decimal(value: Any) -> Optional[Decimal]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    if not number.is_finite():
        return None
    return number


def format_decimal(value: Optional[Decimal]) -> Optional[str]:
    if value is None:
        return None
    normalized = value.normalize()
    if normalized == normalized.to_integral():
        return str(normalized.quantize(Decimal("1")))
    return format(normalized, "f").rstrip("0").rstrip(".")


def normalize_token(value: Any) -> str:
    token = str(value or "").strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    if not token or any(char.isspace() for char in token):
        return ""
    if any(ord(char) < 32 or ord(char) == 127 for char in token):
        return ""
    return token


def _json_accounts(value: Any) -> List[Account]:
    items = value.get("accounts") if isinstance(value, dict) else value
    if not isinstance(items, list):
        raise ConfigError("XINGCHI account JSON must be a list or an object with accounts[]")
    accounts: List[Account] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        token = normalize_token(
            item.get("token")
            or item.get("panelToken")
            or item.get("access")
            or item.get("key")
        )
        if not token:
            continue
        refresh = normalize_token(
            item.get("refresh")
            or item.get("refreshToken")
            or item.get("refresh_token")
        )
        name = str(
            item.get("name") or item.get("label") or item.get("note") or ""
        ).strip()
        accounts.append(Account(name=name, token=token, refresh=refresh))
    return accounts


def parse_accounts(raw: str) -> List[Account]:
    text = str(raw or "").strip()
    if not text:
        return []
    if text.startswith("[") or text.startswith("{"):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as error:
            raise ConfigError("XINGCHI account JSON is invalid: %s" % error) from error
        accounts = _json_accounts(parsed)
    else:
        accounts = []
        for line_number, raw_line in enumerate(text.splitlines(), 1):
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            refresh = ""
            if "|" in line:
                parts = line.split("|", 2)
                if len(parts) == 3:
                    name, token, refresh = parts
                else:
                    name, token = parts
            else:
                name, token = "", line
            normalized = normalize_token(token)
            if not normalized:
                raise ConfigError("XINGCHI account line %d has no valid token" % line_number)
            accounts.append(
                Account(name=name.strip(), token=normalized, refresh=normalize_token(refresh))
            )

    deduped: List[Account] = []
    seen = set()
    for account in accounts:
        if account.token in seen:
            continue
        seen.add(account.token)
        deduped.append(account)
    return deduped


def load_accounts(account_file: Optional[str] = None) -> List[Account]:
    raw = env_text(TOKENS_ENV) or env_text(TOKEN_ENV)
    if not raw:
        path = account_file or env_text(ACCOUNT_FILE_ENV)
        if not path and Path(DEFAULT_ACCOUNT_FILE).exists():
            path = DEFAULT_ACCOUNT_FILE
        if path:
            try:
                raw = Path(path).read_text(encoding="utf-8")
            except OSError as error:
                raise ConfigError("cannot read XINGCHI account file: %s" % error) from error
    accounts = parse_accounts(raw)
    if not accounts:
        raise ConfigError(
            "XINGCHI_TOKENS, XINGCHI_TOKEN, or XINGCHI_ACCOUNT_FILE is not configured"
        )
    return accounts


def parse_only(value: str, total: int) -> set[int]:
    if not value.strip():
        return set(range(1, total + 1))
    selected: set[int] = set()
    for part in value.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            start_text, end_text = part.split("-", 1)
            try:
                start, end = int(start_text), int(end_text)
            except ValueError as error:
                raise ConfigError("invalid --only range: %s" % part) from error
            if start > end:
                start, end = end, start
            selected.update(range(start, end + 1))
        else:
            try:
                selected.add(int(part))
            except ValueError as error:
                raise ConfigError("invalid --only item: %s" % part) from error
    if not selected or min(selected) < 1 or max(selected) > total:
        raise ConfigError("--only contains an account outside 1..%d" % total)
    return selected


def unwrap_data(payload: Any) -> Any:
    if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
        return payload["data"]
    return payload


def payload_code(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    for source in (payload, payload.get("data")):
        if not isinstance(source, dict):
            continue
        for key in ("code", "reason", "error"):
            value = source.get(key)
            if isinstance(value, dict):
                value = value.get("code") or value.get("type")
            if value is not None and str(value).strip():
                return str(value).strip()
    return ""


def payload_message(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    for source in (payload, payload.get("data")):
        if not isinstance(source, dict):
            continue
        for key in ("message", "msg", "desc", "detail"):
            value = source.get(key)
            if value is not None and str(value).strip():
                return str(value).strip()
    return ""


def is_auth_error(status: int, payload: Any) -> bool:
    code = payload_code(payload).upper()
    return status in (401, 403) or code in {
        "INVALID_TOKEN",
        "UNAUTHORIZED",
        "TOKEN_EXPIRED",
        "AUTH_EXPIRED",
    }


def parse_status(payload: Any, status: int = 0) -> CheckinStatus:
    if is_auth_error(status, payload):
        raise SessionExpired("Xingchi panel login expired")
    code = payload_code(payload).upper()
    if payload.get("success") is False or code not in {"", "0", "SUCCESS"}:
        raise APIError(
            "Xingchi check-in status returned a business error: %s"
            % (payload_message(payload) or code),
            status=status,
            code=code or "INVALID_RESPONSE",
        )
    data = unwrap_data(payload)
    if not isinstance(data, dict):
        raise APIError(
            "Xingchi check-in data is not an object",
            status=status,
            code="INVALID_RESPONSE",
        )
    enabled = data.get("enabled")
    claimed = data.get("claimed_today")
    if not isinstance(enabled, bool) or not isinstance(claimed, bool):
        raise APIError(
            "Xingchi check-in response lacks enabled/claimed_today booleans",
            status=status,
            code="INVALID_RESPONSE",
        )
    return CheckinStatus(
        enabled=enabled,
        claimed_today=claimed,
        amount=parse_decimal(data.get("amount")),
        total_count=parse_decimal(data.get("total_count")),
        total_amount=parse_decimal(data.get("total_amount")),
        next_claim_at=str(data.get("next_claim_at") or ""),
    )


def jwt_expiry(token: Any) -> float:
    """JWT exp（秒）；非 JWT 或解析失败返回 0。"""
    parts = str(token or "").split(".")
    if len(parts) != 3:
        return 0
    try:
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload.encode("ascii")))
        exp = float(data.get("exp") or 0)
        return exp if exp > 0 else 0
    except Exception:
        return 0


class XingchiClient:
    """HTTP client with a replaceable session factory for offline tests."""

    def __init__(
        self,
        api_base: str = API_BASE,
        timeout: float = DEFAULT_TIMEOUT,
        wait_seconds: float = DEFAULT_WAIT_SECONDS,
        proxy: str = "",
        session_factory: Any = None,
        sleeper: Any = time.sleep,
    ) -> None:
        self.api_base = str(api_base or API_BASE).rstrip("/")
        self.timeout = max(1.0, float(timeout))
        self.wait_seconds = max(0.0, float(wait_seconds))
        self.proxy = str(proxy or "").strip()
        self.session_factory = session_factory or requests.Session
        self.sleeper = sleeper
        self._tokens: Dict[str, str] = {}
        self._refreshed_refresh: Dict[str, str] = {}

    def _new_session(self) -> Any:
        session = self.session_factory()
        session.headers.update(
            {
                "Accept": "application/json",
                "User-Agent": "Xingchi-Daily/1.0",
            }
        )
        if self.proxy:
            session.proxies.update({"http": self.proxy, "https": self.proxy})
        return session

    def _refresh_account(self, account: Account) -> str:
        """POST /api/v1/auth/refresh 换新会话；失败抛 APIError。"""
        if not account.refresh:
            return ""
        session = self._new_session()
        try:
            response = session.request(
                "POST",
                self.api_base + REFRESH_PATH,
                headers={"Accept": "application/json", "Content-Type": "application/json"},
                json={"refresh_token": self._refreshed_refresh.get(account.token, account.refresh)},
                timeout=self.timeout,
                allow_redirects=False,
            )
        except requests.RequestException as error:
            raise APIError(
                "Xingchi token refresh failed: %s" % sanitize_message(error, account)
            ) from error
        finally:
            session.close()
        status = int(getattr(response, "status_code", 0) or 0)
        try:
            payload = json.loads(
                getattr(response, "text", ""),
                parse_float=Decimal,
                parse_int=int,
            )
        except (json.JSONDecodeError, TypeError):
            payload = None
        if status != 200 or not isinstance(payload, dict):
            raise APIError(
                "Xingchi token refresh failed (HTTP %d)" % status,
                status=status,
                code="REFRESH_FAILED",
            )
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        token = str(
            data.get("access_token") or data.get("accessToken") or ""
        ).strip()
        if not token:
            raise APIError("Xingchi token refresh returned no access_token")
        new_refresh = str(
            data.get("refresh_token") or data.get("refreshToken") or ""
        ).strip()
        if new_refresh:
            self._refreshed_refresh[account.token] = new_refresh
        self._tokens[account.token] = token
        return token

    def _request(
        self,
        account: Account,
        method: str,
        path: str = CHECKIN_PATH,
        body: Any = None,
    ) -> Tuple[int, Any]:
        token = self._tokens.get(account.token, account.token)
        expiry = jwt_expiry(token)
        if account.refresh and expiry and expiry <= time.time():
            token = self._refresh_account(account)
        status, payload = self._raw_request(account, method, path, body, token)
        if status == 401 and account.refresh:
            token = self._refresh_account(account)
            status, payload = self._raw_request(account, method, path, body, token)
        return status, payload

    def _raw_request(
        self,
        account: Account,
        method: str,
        path: str,
        body: Any,
        token: str,
    ) -> Tuple[int, Any]:
        session = self._new_session()
        headers = {
            "Authorization": "Bearer %s" % token,
            "Accept": "application/json",
        }
        kwargs: Dict[str, Any] = {
            "headers": headers,
            "timeout": self.timeout,
            "allow_redirects": False,
        }
        if body is not None:
            kwargs["json"] = body
        try:
            response = session.request(
                method,
                self.api_base + path,
                **kwargs,
            )
        except requests.RequestException as error:
            raise APIError(
                "Xingchi network request failed: %s"
                % sanitize_message(error, account)
            ) from error
        finally:
            session.close()

        status = int(getattr(response, "status_code", 0) or 0)
        if 300 <= status < 400:
            raise APIError(
                "Xingchi returned a redirect (HTTP %d)" % status,
                status=status,
                code="REDIRECT",
            )
        try:
            payload = json.loads(
                getattr(response, "text", ""),
                parse_float=Decimal,
                parse_int=int,
            )
        except (json.JSONDecodeError, TypeError) as error:
            raise APIError(
                "Xingchi returned non-JSON data (HTTP %d)" % status,
                status=status,
                code="INVALID_JSON",
            ) from error
        if not isinstance(payload, dict):
            raise APIError(
                "Xingchi JSON top level is not an object (HTTP %d)" % status,
                status=status,
                code="INVALID_RESPONSE",
            )
        return status, payload

    def status(self, account: Account) -> Tuple[int, Any, CheckinStatus]:
        status, payload = self._request(account, "GET")
        return status, payload, parse_status(payload, status)

    def claim(self, account: Account) -> Tuple[int, Any]:
        return self._request(account, "POST")

    def get(self, account: Account, path: str) -> Tuple[int, Any]:
        return self._request(account, "GET", path)

    def post(self, account: Account, path: str, body: Any = None) -> Tuple[int, Any]:
        return self._request(account, "POST", path, body)


def claim_amount(payload: Any) -> Optional[Decimal]:
    data = unwrap_data(payload)
    if isinstance(data, dict):
        value = parse_decimal(data.get("amount"))
        if value is not None:
            return value
        nested = data.get("status")
        if isinstance(nested, dict):
            return parse_decimal(nested.get("amount"))
    return None


def _run_checkin(
    index: int,
    account: Account,
    client: XingchiClient,
    query_only: bool = False,
) -> RunResult:
    label = account.label
    try:
        http_status, _, before = client.status(account)
        if not before.enabled:
            return RunResult(
                index=index,
                label=label,
                status="INACTIVE",
                message="站点当前没有开启每日签到活动",
                http_status=http_status,
                amount=before.amount,
                total_count=before.total_count,
                total_amount=before.total_amount,
                next_claim_at=before.next_claim_at,
            )
        if query_only:
            return RunResult(
                index=index,
                label=label,
                status="QUERY",
                message="查询完成；未发送签到请求",
                http_status=http_status,
                amount=before.amount,
                total_count=before.total_count,
                total_amount=before.total_amount,
                next_claim_at=before.next_claim_at,
                detail_lines=[
                    "今日已签：%s" % ("是" if before.claimed_today else "否"),
                    "今日奖励：%s" % (format_decimal(before.amount) or "-"),
                ],
            )
        if before.claimed_today:
            return RunResult(
                index=index,
                label=label,
                status="ALREADY",
                message="今日已签到（服务端状态确认）",
                http_status=http_status,
                amount=before.amount,
                total_count=before.total_count,
                total_amount=before.total_amount,
                next_claim_at=before.next_claim_at,
            )

        claim_status, claim_payload = client.claim(account)
        if is_auth_error(claim_status, claim_payload):
            raise SessionExpired("Xingchi panel login expired")
        claim_code = payload_code(claim_payload).upper()
        claim_message = sanitize_message(payload_message(claim_payload), account)
        if claim_status == 409 or claim_code == "CHECKIN_ALREADY_CLAIMED":
            already = True
        elif not 200 <= claim_status < 300:
            return RunResult(
                index=index,
                label=label,
                status="API_ERROR",
                message=claim_message or "签到请求失败（HTTP %d）" % claim_status,
                http_status=claim_status,
                amount=before.amount,
                total_count=before.total_count,
                total_amount=before.total_amount,
                next_claim_at=before.next_claim_at,
            )
        else:
            already = False

        if client.wait_seconds:
            client.sleeper(client.wait_seconds)
        try:
            read_status, _, after = client.status(account)
        except SessionExpired:
            return RunResult(
                index=index,
                label=label,
                status="AUTH_EXPIRED",
                message="领取请求已发出，但回读时登录态失效，结果未确认",
                http_status=claim_status,
                amount=claim_amount(claim_payload) or before.amount,
            )
        except XingchiError as error:
            return RunResult(
                index=index,
                label=label,
                status="UNCONFIRMED",
                message="领取请求已发出，但服务端状态回读失败：%s"
                % sanitize_message(error, account),
                http_status=claim_status,
                amount=claim_amount(claim_payload) or before.amount,
            )

        if after.claimed_today:
            amount = claim_amount(claim_payload) or after.amount
            return RunResult(
                index=index,
                label=label,
                status="ALREADY" if already else "CLAIMED",
                message=(
                    "今日已签到（服务端回读确认）"
                    if already
                    else "签到成功，服务端已确认今日签到"
                ),
                http_status=read_status,
                amount=amount,
                total_count=after.total_count,
                total_amount=after.total_amount,
                next_claim_at=after.next_claim_at,
            )

        return RunResult(
            index=index,
            label=label,
            status="UNCONFIRMED",
            message="领取请求已返回，但服务端 claimed_today 仍为 false，不能确认到账",
            http_status=read_status,
            amount=claim_amount(claim_payload) or after.amount,
            total_count=after.total_count,
            total_amount=after.total_amount,
            next_claim_at=after.next_claim_at,
        )
    except SessionExpired as error:
        return RunResult(
            index=index,
            label=label,
            status="AUTH_EXPIRED",
            message=sanitize_message(error, account),
        )
    except APIError as error:
        return RunResult(
            index=index,
            label=label,
            status="UNCONFIRMED"
            if error.code in {"INVALID_RESPONSE", "INVALID_JSON"}
            else "API_ERROR",
            message=sanitize_message(error, account),
            http_status=error.status,
        )


TASK_OK_STATUSES = {"CLAIMED", "ALREADY", "DONE", "QUERY", "INACTIVE", "SKIPPED", "INFO"}


def _int_of(value: Any) -> Optional[int]:
    number = parse_decimal(value)
    if number is None:
        return None
    try:
        return int(number)
    except (ValueError, OverflowError):
        return None


def _task_row(
    name: str,
    status: str,
    message: Any,
    credit: Optional[Decimal] = None,
    **extra: Any,
) -> Dict[str, Any]:
    row: Dict[str, Any] = {
        "name": name,
        "status": status,
        "ok": status in TASK_OK_STATUSES,
        "message": sanitize_message(message),
        "credit": format_decimal(credit) if credit is not None else None,
    }
    for key, value in extra.items():
        if isinstance(value, Decimal):
            row[key] = format_decimal(value)
        else:
            row[key] = value
    return row


def _task_error(name: str, status: str, payload: Any, fallback: str) -> Dict[str, Any]:
    code = payload_code(payload).upper()
    message = payload_message(payload) or fallback
    if code and code not in {"0", "SUCCESS"}:
        message = "%s（%s）" % (message, code)
    return _task_row(name, status, message)


def _payload_is_success(status: int, payload: Any) -> bool:
    if status < 200 or status >= 300 or not isinstance(payload, dict):
        return False
    if payload.get("success") is False:
        return False
    return payload_code(payload).upper() in {"", "0", "SUCCESS"}


def run_lottery(
    account: Account,
    client: XingchiClient,
    query_only: bool = False,
    max_loops: int = DEFAULT_MAX_TASK_LOOPS,
) -> Dict[str, Any]:
    name = "lottery"
    try:
        status, payload = client.get(account, LOTTERY_PATH)
    except SessionExpired as error:
        return _task_row(name, "AUTH_EXPIRED", error)
    except APIError as error:
        return _task_row(name, "ERROR", error)
    if is_auth_error(status, payload):
        return _task_row(name, "AUTH_EXPIRED", "转盘抽奖登录态失效")
    if status == 404:
        return _task_row(name, "SKIPPED", "站点未开放转盘抽奖接口")
    if not _payload_is_success(status, payload):
        return _task_error(name, "ERROR", payload, "转盘抽奖状态查询失败（HTTP %d）" % status)
    data = unwrap_data(payload)
    if not isinstance(data, dict):
        return _task_row(name, "ERROR", "转盘抽奖状态数据格式异常")
    enabled = bool(data.get("enabled"))
    tickets = _int_of(data.get("available_tickets")) or 0
    daily_limit = _int_of(data.get("daily_limit")) or 0
    draws_today = _int_of(data.get("draws_today")) or 0
    if not enabled:
        return _task_row(name, "INACTIVE", "站点当前未开启转盘抽奖")
    if query_only:
        limit_text = "/%d" % daily_limit if daily_limit > 0 else ""
        return _task_row(
            name,
            "QUERY",
            "转盘抽奖查询：可用 %d 次，今日已抽 %d%s" % (tickets, draws_today, limit_text),
            tickets=tickets,
            draws_today=draws_today,
        )

    draws = 0
    wins = 0
    blind_boxes = 0
    prize_total = Decimal("0")
    note = ""
    while tickets > 0 and (daily_limit <= 0 or draws_today < daily_limit) and draws < max_loops:
        try:
            draw_status, draw_payload = client.post(account, LOTTERY_DRAW_PATH)
        except SessionExpired as error:
            return _task_row(name, "AUTH_EXPIRED", error)
        except APIError as error:
            note = sanitize_message(error, account)
            break
        if is_auth_error(draw_status, draw_payload):
            return _task_row(name, "AUTH_EXPIRED", "转盘抽奖登录态失效")
        draw_code = payload_code(draw_payload).upper()
        if draw_status == 404:
            note = "站点未开放转盘抽奖接口"
            break
        if not _payload_is_success(draw_status, draw_payload):
            if draw_code in {"LOTTERY_NO_TICKET", "LOTTERY_DAILY_LIMIT"}:
                note = payload_message(draw_payload) or (
                    "今日抽奖次数已用完" if draw_code == "LOTTERY_DAILY_LIMIT" else "暂无抽奖机会"
                )
            elif draw_code == "LOTTERY_BUSY":
                note = payload_message(draw_payload) or "上一次抽奖还在处理，稍后再试"
            else:
                note = payload_message(draw_payload) or "抽奖失败（HTTP %d）" % draw_status
            break
        data2 = unwrap_data(draw_payload)
        if not isinstance(data2, dict):
            note = "抽奖响应格式异常"
            break
        draws += 1
        prize = parse_decimal(data2.get("prize_amount")) or Decimal("0")
        prize_total += prize
        if prize > 0:
            wins += 1
        if str(data2.get("prize_kind") or "").strip() == "blind_box":
            blind_boxes += 1
        next_tickets = _int_of(data2.get("available_tickets"))
        tickets = next_tickets if next_tickets is not None else tickets - 1
        next_draws = _int_of(data2.get("draws_today"))
        draws_today = next_draws if next_draws is not None else draws_today + 1
        if daily_limit > 0 and draws_today >= daily_limit:
            break
    if draws >= max_loops and tickets > 0 and (daily_limit <= 0 or draws_today < daily_limit):
        note = "达到单次执行上限 %d 次" % max_loops

    if draws > 0:
        message = "转盘抽奖 %d 次，到账 %s 额度，盲盒 +%d" % (
            draws,
            format_decimal(prize_total) or "0",
            blind_boxes,
        )
        if note:
            message += "；%s" % note
        return _task_row(
            name,
            "CLAIMED",
            message,
            prize_total,
            draws=draws,
            wins=wins,
            blind_boxes=blind_boxes,
        )
    if note:
        return _task_row(name, "ERROR", "转盘抽奖未完成：%s" % note, Decimal("0"), draws=0)
    return _task_row(name, "DONE", "转盘抽奖：暂无可用机会", Decimal("0"), draws=0)


def run_blind_box(
    account: Account,
    client: XingchiClient,
    query_only: bool = False,
    max_loops: int = DEFAULT_MAX_TASK_LOOPS,
) -> Dict[str, Any]:
    name = "blindbox"
    try:
        status, payload = client.get(account, BLIND_BOX_PATH)
    except SessionExpired as error:
        return _task_row(name, "AUTH_EXPIRED", error)
    except APIError as error:
        return _task_row(name, "ERROR", error)
    if is_auth_error(status, payload):
        return _task_row(name, "AUTH_EXPIRED", "盲盒登录态失效")
    if status == 404:
        return _task_row(name, "SKIPPED", "站点未开放盲盒接口")
    if not _payload_is_success(status, payload):
        return _task_error(name, "ERROR", payload, "盲盒状态查询失败（HTTP %d）" % status)
    data = unwrap_data(payload)
    if not isinstance(data, dict):
        return _task_row(name, "ERROR", "盲盒状态数据格式异常")
    enabled = bool(data.get("enabled"))
    available = _int_of(data.get("available")) or 0
    if not enabled:
        return _task_row(name, "INACTIVE", "站点当前未开启盲盒")
    if query_only:
        return _task_row(name, "QUERY", "盲盒查询：待开 %d 个" % available, available=available)

    opened = 0
    prize_total = Decimal("0")
    dedicated = Decimal("0")
    note = ""
    while available > 0 and opened < max_loops:
        try:
            open_status, open_payload = client.post(account, BLIND_BOX_OPEN_PATH)
        except SessionExpired as error:
            return _task_row(name, "AUTH_EXPIRED", error)
        except APIError as error:
            note = sanitize_message(error, account)
            break
        if is_auth_error(open_status, open_payload):
            return _task_row(name, "AUTH_EXPIRED", "盲盒登录态失效")
        open_code = payload_code(open_payload).upper()
        if open_status == 404:
            note = "站点未开放盲盒接口"
            break
        if not _payload_is_success(open_status, open_payload):
            if open_code in {"BLIND_BOX_NO_CHANCE", "LOTTERY_BUSY"}:
                note = payload_message(open_payload) or (
                    "暂无盲盒可开" if open_code == "BLIND_BOX_NO_CHANCE" else "上一次开盒还在处理，稍后再试"
                )
            else:
                note = payload_message(open_payload) or "开盲盒失败（HTTP %d）" % open_status
            break
        data2 = unwrap_data(open_payload)
        if not isinstance(data2, dict):
            note = "开盲盒响应格式异常"
            break
        opened += 1
        amount = parse_decimal(data2.get("prize_amount")) or Decimal("0")
        prize_total += amount
        if str(data2.get("prize_kind") or "").strip() == "dedicated":
            dedicated += amount
        next_available = _int_of(data2.get("available"))
        available = next_available if next_available is not None else available - 1
    if opened >= max_loops and available > 0:
        note = "达到单次执行上限 %d 次" % max_loops

    if opened > 0:
        message = "开盲盒 %d 个，到账 %s 额度" % (opened, format_decimal(prize_total) or "0")
        if dedicated > 0:
            message += "（其中专属额度 %s）" % format_decimal(dedicated)
        if note:
            message += "；%s" % note
        return _task_row(
            name,
            "CLAIMED",
            message,
            prize_total,
            opened=opened,
            dedicated=dedicated,
        )
    if note:
        return _task_row(name, "ERROR", "开盲盒未完成：%s" % note, Decimal("0"), opened=0)
    return _task_row(name, "DONE", "开盲盒：暂无待开盲盒", Decimal("0"), opened=0)


def run_affiliate(
    account: Account,
    client: XingchiClient,
    query_only: bool = False,
) -> Dict[str, Any]:
    name = "affiliate"
    try:
        status, payload = client.get(account, AFFILIATE_PATH)
    except SessionExpired as error:
        return _task_row(name, "AUTH_EXPIRED", error)
    except APIError as error:
        return _task_row(name, "ERROR", error)
    if is_auth_error(status, payload):
        return _task_row(name, "AUTH_EXPIRED", "邀请返利登录态失效")
    if status == 404:
        return _task_row(name, "SKIPPED", "站点未开放邀请返利接口")
    if not _payload_is_success(status, payload):
        return _task_error(name, "ERROR", payload, "邀请返利查询失败（HTTP %d）" % status)
    data = unwrap_data(payload)
    if not isinstance(data, dict):
        return _task_row(name, "ERROR", "邀请返利数据格式异常")
    quota = parse_decimal(data.get("aff_quota")) or Decimal("0")
    count = _int_of(data.get("aff_count")) or 0
    frozen = parse_decimal(data.get("aff_frozen_quota")) or Decimal("0")
    if query_only:
        return _task_row(
            name,
            "QUERY",
            "邀请返利查询：可转 %s 额度，已邀请 %d 人，冻结中 %s"
            % (format_decimal(quota) or "0", count, format_decimal(frozen) or "0"),
            quota=quota,
            invited=count,
        )
    if quota <= 0:
        return _task_row(
            name,
            "DONE",
            "邀请返利：当前没有可转入额度（已邀请 %d 人，冻结中 %s）"
            % (count, format_decimal(frozen) or "0"),
            Decimal("0"),
            invited=count,
        )
    try:
        tr_status, tr_payload = client.post(account, AFFILIATE_TRANSFER_PATH)
    except SessionExpired as error:
        return _task_row(name, "AUTH_EXPIRED", error)
    except APIError as error:
        return _task_row(name, "ERROR", error)
    if is_auth_error(tr_status, tr_payload):
        return _task_row(name, "AUTH_EXPIRED", "邀请返利登录态失效")
    if tr_status == 404:
        return _task_row(name, "SKIPPED", "站点未开放返利转入接口")
    if not _payload_is_success(tr_status, tr_payload):
        return _task_error(name, "ERROR", tr_payload, "返利转入失败（HTTP %d）" % tr_status)
    tr_data = unwrap_data(tr_payload)
    transferred: Optional[Decimal] = None
    if isinstance(tr_data, dict):
        transferred = parse_decimal(tr_data.get("transferred_quota"))
    else:
        transferred = parse_decimal(tr_data)
    if transferred is None:
        transferred = quota
    return _task_row(
        name,
        "CLAIMED" if transferred > 0 else "DONE",
        "邀请返利：已转入余额 %s 额度" % (format_decimal(transferred) or "0"),
        transferred,
        invited=count,
    )


def run_welfare(
    account: Account,
    client: XingchiClient,
    query_only: bool = False,
) -> Dict[str, Any]:
    name = "welfare"
    try:
        status, payload = client.get(account, WELFARE_PATH)
    except SessionExpired as error:
        return _task_row(name, "AUTH_EXPIRED", error)
    except APIError as error:
        return _task_row(name, "ERROR", error)
    if is_auth_error(status, payload):
        return _task_row(name, "AUTH_EXPIRED", "福利中心登录态失效")
    if status == 404:
        return _task_row(name, "SKIPPED", "站点未开放福利中心接口")
    if not _payload_is_success(status, payload):
        return _task_error(name, "ERROR", payload, "福利中心查询失败（HTTP %d）" % status)
    data = unwrap_data(payload)
    if not isinstance(data, dict):
        return _task_row(name, "ERROR", "福利中心数据格式异常")
    rebate = data.get("rebate") if isinstance(data.get("rebate"), dict) else {}
    spent = parse_decimal(rebate.get("spent")) or Decimal("0")
    rebated = parse_decimal(rebate.get("rebated")) or Decimal("0")
    tickets = _int_of(data.get("available_tickets")) or 0
    boxes = _int_of(data.get("available_blind_boxes")) or 0
    message = "福利：今日消耗 %s，返利 +%s，转盘机会 %d，盲盒 %d" % (
        format_decimal(spent) or "0",
        format_decimal(rebated) or "0",
        tickets,
        boxes,
    )
    return _task_row(
        name,
        "INFO",
        message,
        None,
        tickets=tickets,
        blind_boxes=boxes,
        rebated=rebated,
        spent=spent,
    )


def normalize_tasks(
    tasks: Optional[Sequence[str]] = None,
    skip: Optional[Sequence[str]] = None,
) -> Tuple[str, ...]:
    if tasks is None:
        raw = env_text(TASKS_ENV)
        selected = (
            [part.strip().lower() for part in raw.split(",") if part.strip()]
            if raw
            else list(DEFAULT_TASKS)
        )
    elif isinstance(tasks, str):
        selected = [part.strip().lower() for part in tasks.split(",") if part.strip()]
    else:
        selected = [str(part).strip().lower() for part in tasks if str(part).strip()]

    if skip is None:
        raw_skip = env_text(SKIP_TASKS_ENV)
        skipped = {part.strip().lower() for part in raw_skip.split(",") if part.strip()}
    elif isinstance(skip, str):
        skipped = {part.strip().lower() for part in skip.split(",") if part.strip()}
    else:
        skipped = {str(part).strip().lower() for part in skip if str(part).strip()}

    unknown = (set(selected) | skipped) - set(DEFAULT_TASKS)
    if unknown:
        raise ConfigError("unknown task name: %s" % ",".join(sorted(unknown)))
    if not selected:
        raise ConfigError("no task selected")
    return tuple(name for name in DEFAULT_TASKS if name in selected and name not in skipped)


def run_account(
    index: int,
    account: Account,
    client: XingchiClient,
    query_only: bool = False,
    tasks: Optional[Sequence[str]] = None,
    max_loops: int = DEFAULT_MAX_TASK_LOOPS,
) -> RunResult:
    selected = normalize_tasks(tasks)
    if "checkin" in selected:
        result = _run_checkin(index, account, client, query_only=query_only)
    else:
        result = RunResult(
            index=index,
            label=account.label,
            status="SKIPPED",
            message="未选择签到任务",
        )

    if result.status != "AUTH_EXPIRED":
        for name in selected:
            if name == "checkin":
                continue
            if name == "lottery":
                row = run_lottery(account, client, query_only=query_only, max_loops=max_loops)
            elif name == "blindbox":
                row = run_blind_box(account, client, query_only=query_only, max_loops=max_loops)
            elif name == "affiliate":
                row = run_affiliate(account, client, query_only=query_only)
            elif name == "welfare":
                row = run_welfare(account, client, query_only=query_only)
            else:
                continue
            result.tasks.append(row)
            result.detail_lines.append("%s: %s" % (name, row["message"]))

    total = result.amount or Decimal("0")
    for row in result.tasks:
        if row.get("ok"):
            credit = parse_decimal(row.get("credit"))
            if credit is not None:
                total += credit
    result.reward_total = total
    return result


def build_summary(results: Sequence[RunResult]) -> Dict[str, Any]:
    counts: Dict[str, int] = {}
    task_counts: Dict[str, int] = {}
    task_failed = 0
    reward_total = Decimal("0")
    for result in results:
        counts[result.status] = counts.get(result.status, 0) + 1
        if result.reward_total is not None:
            reward_total += result.reward_total
        for row in result.tasks:
            task_counts[row["status"]] = task_counts.get(row["status"], 0) + 1
            if not row.get("ok"):
                task_failed += 1
    return {
        "type": "SUMMARY",
        "provider": PROVIDER,
        "ok": bool(results) and all(result.ok for result in results),
        "accounts": len(results),
        "claimed": counts.get("CLAIMED", 0),
        "already": counts.get("ALREADY", 0),
        "query": counts.get("QUERY", 0),
        "inactive": counts.get("INACTIVE", 0),
        "failed": sum(1 for result in results if not result.ok),
        "task_claimed": task_counts.get("CLAIMED", 0),
        "task_failed": task_failed,
        "reward_total": format_decimal(reward_total),
        "status_counts": counts,
        "task_status_counts": task_counts,
    }


def build_report(results: Sequence[RunResult], summary: Dict[str, Any]) -> str:
    lines = [
        "Xingchi Daily",
        "账号：%d；已领取：%d；今日已签：%d；失败：%d"
        % (
            len(results),
            summary["claimed"],
            summary["already"],
            summary["failed"],
        ),
    ]
    for result in results:
        lines.append(
            "%s 账号%d %s：%s"
            % ("✅" if result.ok else "❌", result.index, result.label, result.message)
        )
        for row in result.tasks:
            lines.append(
                "   %s %s：%s"
                % ("·" if row.get("ok") else "!", row.get("name"), row.get("message"))
            )
    return "\n".join(lines)


def _post_notification(url: str, payload: Dict[str, Any]) -> None:
    requests.post(url, json=payload, timeout=10)


def notify_all(title: str, content: str) -> None:
    pushplus = env_text("PUSHPLUS_TOKEN")
    if pushplus:
        try:
            _post_notification(
                "https://www.pushplus.plus/send",
                {
                    "token": pushplus,
                    "title": title,
                    "content": content,
                    "template": "markdown",
                },
            )
        except requests.RequestException:
            pass
    wecom = env_text("WECOM_WEBHOOK")
    if wecom:
        try:
            _post_notification(wecom, {"msgtype": "markdown", "markdown": {"content": content}})
        except requests.RequestException:
            pass
    dingtalk = env_text("DINGTALK_WEBHOOK")
    if dingtalk:
        try:
            _post_notification(
                dingtalk,
                {"msgtype": "markdown", "markdown": {"title": title, "text": content}},
            )
        except requests.RequestException:
            pass
    bark = env_text("BARK_URL")
    if bark:
        try:
            requests.get(bark, params={"title": title, "body": content}, timeout=10)
        except requests.RequestException:
            pass
    generic = env_text("GENERIC_WEBHOOK_URL")
    if generic:
        try:
            _post_notification(generic, {"title": title, "content": content})
        except requests.RequestException:
            pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Xingchi daily check-in")
    parser.add_argument("--query", "--status", action="store_true", dest="query", help="read status only")
    parser.add_argument(
        "--tasks",
        default="",
        help="comma-separated tasks: checkin,lottery,blindbox,affiliate,welfare (default all)",
    )
    parser.add_argument("--skip-tasks", default="", help="comma-separated tasks to skip")
    parser.add_argument(
        "--max-loops",
        type=int,
        default=None,
        help="max lottery/blind-box actions per account per run (default %d)" % DEFAULT_MAX_TASK_LOOPS,
    )
    parser.add_argument("--only", default="", help="account indexes, e.g. 1,3-4")
    parser.add_argument("--accounts-file", default="", help="account file path")
    parser.add_argument("--api-base", default="", help="override API base URL")
    parser.add_argument("--wait-seconds", type=float, default=None, help="wait before status readback")
    parser.add_argument("--no-notify", action="store_true", help="disable notifications")
    parser.add_argument("--version", action="version", version=VERSION)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        accounts = load_accounts(args.accounts_file or None)
        selected = parse_only(args.only, len(accounts))
        task_names = normalize_tasks(args.tasks or None, args.skip_tasks or None)
    except ConfigError as error:
        emit(
            {
                "type": "SUMMARY",
                "provider": PROVIDER,
                "ok": False,
                "accounts": 0,
                "error": sanitize_message(error),
            }
        )
        return 2

    wait_seconds = (
        DEFAULT_WAIT_SECONDS
        if args.wait_seconds is None
        else max(0.0, float(args.wait_seconds))
    )
    if args.wait_seconds is None and env_text(WAIT_ENV):
        try:
            wait_seconds = max(0.0, float(env_text(WAIT_ENV)))
        except ValueError:
            pass

    max_loops = DEFAULT_MAX_TASK_LOOPS
    raw_loops = args.max_loops if args.max_loops is not None else env_text(MAX_TASK_LOOPS_ENV)
    if raw_loops:
        try:
            max_loops = max(1, int(raw_loops))
        except (TypeError, ValueError):
            max_loops = DEFAULT_MAX_TASK_LOOPS

    client = XingchiClient(
        api_base=args.api_base or env_text(API_BASE_ENV, API_BASE),
        wait_seconds=wait_seconds,
        proxy=env_text(PROXY_ENV),
    )
    results: List[RunResult] = []
    for index, account in enumerate(accounts, 1):
        if index not in selected:
            continue
        result = run_account(
            index,
            account,
            client,
            query_only=args.query,
            tasks=task_names,
            max_loops=max_loops,
        )
        results.append(result)
        emit(result.as_dict())

    summary = build_summary(results)
    emit(summary)
    if not args.no_notify:
        notify_all("Xingchi Daily", build_report(results, summary))
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

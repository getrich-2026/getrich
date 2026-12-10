"""飞书群自定义机器人 Webhook 通知工具（零额外第三方依赖）。

面向定时日更与服务巡检的异常告警推送：
- 仅使用 Python 标准库 ``urllib.request``，保持 ``gr-tools`` 叶子包轻量；
- 支持可选 HMAC-SHA256 加签（飞书机器人安全设置「签名校验」）；
- 凭证字段不进入 ``repr`` 与异常日志，发送失败记录日志后返回 ``False``，不阻断主任务。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

from gr_tools.config import Environment, SettingsError


logger = logging.getLogger(__name__)

_SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
_MAX_TEXT_BYTES = 10_000
_LEVEL_META: dict[str, tuple[str, str]] = {
    "error": ("red", "[ERROR]"),
    "warning": ("orange", "[WARN]"),
    "ok": ("green", "[OK]"),
    "info": ("blue", "[INFO]"),
}

AlertLevel = Literal["error", "warning", "info", "ok"]
HttpTransport = Callable[[str, bytes, dict[str, str], float], tuple[int, bytes]]

__all__ = [
    "AlertLevel",
    "FeishuNotifier",
    "FeishuWebhookConfig",
    "sign_feishu_webhook",
]


def _validate_webhook_url(url: str) -> str:
    cleaned = url.strip()
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise SettingsError("FEISHU_WEBHOOK_URL must be a valid HTTP(S) URL")
    return cleaned


def sign_feishu_webhook(secret: str, timestamp: int) -> str:
    """按飞书自定义机器人规范生成 HMAC-SHA256 签名。

    飞书签名算法以 ``"{timestamp}\\n{secret}"`` 作为 HMAC 密钥、空字节串为消息。
    """
    key = f"{timestamp}\n{secret}".encode()
    digest = hmac.new(key, b"", digestmod=hashlib.sha256).digest()
    return base64.b64encode(digest).decode("ascii")


def _default_transport(
    url: str, body: bytes, headers: dict[str, str], timeout: float
) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return int(resp.status), resp.read()


@dataclass(frozen=True)
class FeishuWebhookConfig:
    """飞书群自定义机器人配置；URL 与加签密钥均不进入 repr。"""

    webhook_url: str = field(repr=False)
    secret: str | None = field(default=None, repr=False)
    timeout: float = 10.0
    retries: int = 3

    def __post_init__(self) -> None:
        cleaned_url = _validate_webhook_url(self.webhook_url)
        object.__setattr__(self, "webhook_url", cleaned_url)
        if self.secret is not None:
            cleaned_secret = self.secret.strip() or None
            object.__setattr__(self, "secret", cleaned_secret)
        if not isinstance(self.timeout, (int, float)) or self.timeout <= 0:
            raise SettingsError("FEISHU_WEBHOOK_TIMEOUT must be a positive number")
        if isinstance(self.retries, bool) or self.retries < 1:
            raise SettingsError("FEISHU_WEBHOOK_RETRIES must be an integer >= 1")

    @classmethod
    def from_env(
        cls, env: Environment | Mapping[str, str] | None = None
    ) -> FeishuWebhookConfig | None:
        """从环境变量构造配置；未设置 ``FEISHU_WEBHOOK_URL`` 时返回 ``None``。"""
        if isinstance(env, Environment):
            source: Mapping[str, str] = env.values
        elif env is None:
            source = os.environ
        else:
            source = env

        raw_url = (source.get("FEISHU_WEBHOOK_URL") or "").strip()
        if not raw_url:
            return None

        raw_secret = (source.get("FEISHU_WEBHOOK_SECRET") or "").strip() or None
        raw_timeout = (source.get("FEISHU_WEBHOOK_TIMEOUT") or "").strip()
        raw_retries = (source.get("FEISHU_WEBHOOK_RETRIES") or "").strip()

        timeout = 10.0
        if raw_timeout:
            try:
                timeout = float(raw_timeout)
            except ValueError as exc:
                raise SettingsError("FEISHU_WEBHOOK_TIMEOUT must be a valid float") from exc

        retries = 3
        if raw_retries:
            try:
                retries = int(raw_retries)
            except ValueError as exc:
                raise SettingsError("FEISHU_WEBHOOK_RETRIES must be a valid integer") from exc

        return cls(
            webhook_url=raw_url,
            secret=raw_secret,
            timeout=timeout,
            retries=retries,
        )


class FeishuNotifier:
    """飞书群自定义机器人 Webhook 通知器。

    支持文本（``text``）、富文本（``post``）、交互式卡片（``interactive``）
    与运维告警卡片（``send_alert``）；网络或业务错误隔离在返回布尔值内，不向外抛异常。
    """

    def __init__(
        self,
        webhook_url: str,
        *,
        secret: str | None = None,
        timeout: float = 10.0,
        retries: int = 3,
        transport: HttpTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._config = FeishuWebhookConfig(
            webhook_url=webhook_url,
            secret=secret,
            timeout=timeout,
            retries=retries,
        )
        self._transport = transport or _default_transport
        self._sleep = sleep
        self._clock = clock

    @classmethod
    def from_config(
        cls,
        config: FeishuWebhookConfig,
        *,
        transport: HttpTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
    ) -> FeishuNotifier:
        return cls(
            config.webhook_url,
            secret=config.secret,
            timeout=config.timeout,
            retries=config.retries,
            transport=transport,
            sleep=sleep,
            clock=clock,
        )

    @classmethod
    def from_env(
        cls,
        env: Environment | Mapping[str, str] | None = None,
        *,
        transport: HttpTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
    ) -> FeishuNotifier | None:
        """按环境变量创建通知器；未配置 Webhook URL 时返回 ``None``。"""
        cfg = FeishuWebhookConfig.from_env(env)
        if cfg is None:
            return None
        return cls.from_config(cfg, transport=transport, sleep=sleep, clock=clock)

    def __repr__(self) -> str:
        return (
            f"FeishuNotifier(signed={self._config.secret is not None}, "
            f"timeout={self._config.timeout}, retries={self._config.retries})"
        )

    def send(self, msg_type: str, content: str | dict[str, Any]) -> bool:
        """发送指定类型的飞书 Webhook 消息。"""
        payload = self._build_payload(msg_type, content)
        if payload is None:
            return False
        return self._post_with_retry(payload)

    def send_text(
        self,
        message: str,
        *,
        mentioned_list: Sequence[str] | None = None,
    ) -> bool:
        """发送纯文本消息，可选附带 ``<at user_id="...">`` 提及。"""
        if len(message.encode("utf-8")) > _MAX_TEXT_BYTES:
            logger.warning(
                "Feishu text message exceeds %d UTF-8 bytes; delivery may fail", _MAX_TEXT_BYTES
            )
        full_text = message
        if mentioned_list:
            tags = " ".join(f'<at user_id="{uid}"></at>' for uid in mentioned_list if uid)
            if tags:
                full_text = f"{full_text} {tags}"
        return self.send("text", full_text)

    def send_card(
        self,
        title: str,
        content: str,
        *,
        theme: str = "blue",
        mentioned_list: Sequence[str] | None = None,
    ) -> bool:
        """发送交互式 Markdown 卡片消息。"""
        body = content
        if mentioned_list:
            tags = " ".join(f"<at id={uid}></at>" for uid in mentioned_list if uid)
            if tags:
                body = f"{body}\n{tags}"
        card: dict[str, Any] = {
            "config": {"wide_screen_mode": True, "enable_forward": True},
            "header": {
                "template": theme,
                "title": {"tag": "plain_text", "content": title},
            },
            "elements": [
                {"tag": "div", "text": {"tag": "lark_md", "content": body}},
            ],
        }
        return self.send("interactive", card)

    def send_alert(
        self,
        title: str,
        *,
        level: AlertLevel = "error",
        summary: str = "",
        details: Mapping[str, Any] | None = None,
        items: Sequence[str] | None = None,
        host: str | None = None,
        mentioned_list: Sequence[str] | None = None,
    ) -> bool:
        """发送结构化服务器日更/巡检告警卡片（时间固定 Asia/Shanghai）。"""
        theme, tag = _LEVEL_META.get(level, ("blue", "[INFO]"))
        now_str = datetime.fromtimestamp(self._clock(), tz=_SHANGHAI_TZ).strftime(
            "%Y-%m-%d %H:%M:%S %Z"
        )
        host_name = host or socket.gethostname()

        lines: list[str] = [f"**时间**：{now_str}　|　**主机**：`{host_name}`"]
        if summary:
            lines.append(f"**摘要**：{summary}")
        if details:
            for key, value in details.items():
                lines.append(f"- **{key}**：{value}")
        if items:
            lines.append("**异常明细**：")
            for item in items:
                lines.append(f"- {item}")

        card_title = f"{tag} {title}" if not title.startswith(tag) else title
        return self.send_card(
            card_title,
            "\n".join(lines),
            theme=theme,
            mentioned_list=mentioned_list,
        )

    def _build_payload(self, msg_type: str, content: str | dict[str, Any]) -> dict[str, Any] | None:
        data: dict[str, Any] = {"msg_type": msg_type}
        if msg_type == "text":
            data["content"] = {"text": str(content)}
        elif msg_type == "post":
            if isinstance(content, dict):
                if "zh_cn" in content or "en_us" in content:
                    data["content"] = {"post": content}
                elif "post" in content:
                    data["content"] = {"post": content["post"]}
                else:
                    data["content"] = {"post": content}
            else:
                data["content"] = {
                    "post": {
                        "zh_cn": {
                            "title": "",
                            "content": [[{"tag": "text", "text": str(content)}]],
                        }
                    }
                }
        elif msg_type == "interactive":
            if not isinstance(content, dict):
                logger.error("Feishu interactive card content must be a dict")
                return None
            data["card"] = content
        else:
            logger.error("Unsupported Feishu message type: %s", msg_type)
            return None
        return data

    def _post_with_retry(self, payload: dict[str, Any]) -> bool:
        headers = {"Content-Type": "application/json; charset=utf-8"}
        retries = self._config.retries
        for attempt in range(retries):
            outgoing = dict(payload)
            if self._config.secret is not None:
                ts = int(self._clock())
                outgoing["timestamp"] = str(ts)
                outgoing["sign"] = sign_feishu_webhook(self._config.secret, ts)
            body = json.dumps(outgoing, ensure_ascii=False).encode("utf-8")

            try:
                status_code, resp_bytes = self._transport(
                    self._config.webhook_url,
                    body,
                    headers,
                    self._config.timeout,
                )
            except urllib.error.HTTPError as exc:
                status = exc.code
                if 400 <= status < 500 and status != 429:
                    logger.error(
                        "Feishu webhook rejected with HTTP %s; stopping retries",
                        status,
                    )
                    return False
                if not self._wait_retry(attempt, retries, f"HTTP {status}"):
                    return False
                continue
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                if not self._wait_retry(attempt, retries, type(exc).__name__):
                    return False
                continue

            if not (200 <= status_code < 300):
                if 400 <= status_code < 500 and status_code != 429:
                    logger.error(
                        "Feishu webhook returned HTTP %s; stopping retries",
                        status_code,
                    )
                    return False
                if not self._wait_retry(attempt, retries, f"HTTP {status_code}"):
                    return False
                continue

            try:
                resp_json = json.loads(resp_bytes.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                logger.error("Feishu webhook returned non-JSON response (HTTP %s)", status_code)
                return False

            if not isinstance(resp_json, dict):
                logger.error("Feishu webhook returned unexpected JSON payload type")
                return False

            if resp_json.get("code") == 0 or resp_json.get("StatusCode") == 0:
                logger.info("Feishu webhook notification delivered")
                return True

            err_code = resp_json.get("code", resp_json.get("StatusCode"))
            err_msg = resp_json.get("msg", resp_json.get("StatusMessage", "unknown"))
            logger.error("Feishu webhook business error: code=%s msg=%s", err_code, err_msg)
            return False

        return False

    def _wait_retry(self, attempt: int, retries: int, reason: str) -> bool:
        if attempt >= retries - 1:
            logger.error(
                "Feishu webhook delivery failed after %d attempts (%s)",
                retries,
                reason,
            )
            return False
        delay = float(2**attempt)
        logger.warning(
            "Feishu webhook delivery failed (attempt %d/%d, %s); retrying in %.0fs",
            attempt + 1,
            retries,
            reason,
            delay,
        )
        self._sleep(delay)
        return True

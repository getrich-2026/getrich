"""gr_tools.notify 单元测试：飞书群自定义机器人 Webhook、加签、重试与脱敏。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import urllib.error
from pathlib import Path
from typing import Any

import pytest
from gr_tools.config import Environment, SettingsError
from gr_tools.notify import FeishuNotifier, FeishuWebhookConfig, sign_feishu_webhook


SAMPLE_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/test-hook-id"


def test_config_from_env_optional_validation_and_redacted_repr(tmp_path: Path) -> None:
    assert FeishuWebhookConfig.from_env({}) is None
    assert FeishuWebhookConfig.from_env({"FEISHU_WEBHOOK_URL": "   "}) is None

    env = Environment(
        tmp_path,
        {
            "FEISHU_WEBHOOK_URL": SAMPLE_WEBHOOK,
            "FEISHU_WEBHOOK_SECRET": "top-secret-sign-key",
            "FEISHU_WEBHOOK_TIMEOUT": "15.5",
            "FEISHU_WEBHOOK_RETRIES": "4",
        },
    )
    cfg = FeishuWebhookConfig.from_env(env)
    assert cfg is not None
    assert cfg.webhook_url == SAMPLE_WEBHOOK
    assert cfg.secret == "top-secret-sign-key"
    assert cfg.timeout == 15.5
    assert cfg.retries == 4
    # 凭证绝不进入 repr
    assert "test-hook-id" not in repr(cfg)
    assert "top-secret-sign-key" not in repr(cfg)

    notifier = FeishuNotifier.from_config(cfg)
    assert "test-hook-id" not in repr(notifier)
    assert "top-secret-sign-key" not in repr(notifier)
    assert "signed=True" in repr(notifier)

    with pytest.raises(SettingsError, match="FEISHU_WEBHOOK_URL"):
        FeishuWebhookConfig.from_env({"FEISHU_WEBHOOK_URL": "ftp://invalid"})
    with pytest.raises(SettingsError, match="FEISHU_WEBHOOK_TIMEOUT"):
        FeishuWebhookConfig.from_env(
            {"FEISHU_WEBHOOK_URL": SAMPLE_WEBHOOK, "FEISHU_WEBHOOK_TIMEOUT": "-1"}
        )
    with pytest.raises(SettingsError, match="FEISHU_WEBHOOK_RETRIES"):
        FeishuWebhookConfig.from_env(
            {"FEISHU_WEBHOOK_URL": SAMPLE_WEBHOOK, "FEISHU_WEBHOOK_RETRIES": "0"}
        )


def test_sign_feishu_webhook_matches_hmac_sha256_spec() -> None:
    ts = 1795684800
    secret = "demo-secret"
    expected = base64.b64encode(
        hmac.new(f"{ts}\n{secret}".encode(), b"", digestmod=hashlib.sha256).digest()
    ).decode("ascii")
    assert sign_feishu_webhook(secret, ts) == expected


def test_send_text_post_card_and_alert_with_signature() -> None:
    captured: list[dict[str, Any]] = []

    def fake_transport(
        url: str, body: bytes, headers: dict[str, str], timeout: float
    ) -> tuple[int, bytes]:
        assert url == SAMPLE_WEBHOOK
        assert headers["Content-Type"].startswith("application/json")
        assert timeout == 5.0
        captured.append(json.loads(body.decode("utf-8")))
        return 200, b'{"code": 0, "msg": "success", "data": {}}'

    notifier = FeishuNotifier(
        SAMPLE_WEBHOOK,
        secret="sign-secret",
        timeout=5.0,
        retries=2,
        transport=fake_transport,
        clock=lambda: 1795684800.0,
    )

    assert notifier.send_text("日更完成", mentioned_list=["ou_abc", "all"]) is True
    assert captured[-1]["msg_type"] == "text"
    assert '<at user_id="ou_abc"></at>' in captured[-1]["content"]["text"]
    assert captured[-1]["timestamp"] == "1795684800"
    assert captured[-1]["sign"] == sign_feishu_webhook("sign-secret", 1795684800)

    assert notifier.send("post", "纯文本转富文本") is True
    assert captured[-1]["msg_type"] == "post"
    assert captured[-1]["content"]["post"]["zh_cn"]["content"][0][0]["text"] == "纯文本转富文本"

    assert (
        notifier.send_alert(
            "V1 日更与巡检异常",
            level="error",
            summary="发布失效或滞后超限",
            details={"as_of_date": "2026-11-25", "lag": 2},
            items=["daily-blocked.json 存在", "lag > 1"],
            host="prod-ecs-01",
            mentioned_list=["all"],
        )
        is True
    )
    alert_payload = captured[-1]
    assert alert_payload["msg_type"] == "interactive"
    assert alert_payload["card"]["header"]["template"] == "red"
    assert alert_payload["card"]["header"]["title"]["content"] == "[ERROR] V1 日更与巡检异常"
    md = alert_payload["card"]["elements"][0]["text"]["content"]
    assert "prod-ecs-01" in md
    assert "as_of_date" in md
    assert "daily-blocked.json 存在" in md
    assert "<at id=all></at>" in md


def test_retry_on_transient_errors_and_stop_on_4xx_or_business_error() -> None:
    sleeps: list[float] = []
    attempts = 0

    def flaky_transport(
        url: str, body: bytes, headers: dict[str, str], timeout: float
    ) -> tuple[int, bytes]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise TimeoutError("timed out")
        if attempts == 2:
            raise urllib.error.HTTPError(url, 502, "Bad Gateway", {}, None)  # type: ignore[arg-type]
        return 200, b'{"StatusCode": 0, "StatusMessage": "success"}'

    notifier = FeishuNotifier(
        SAMPLE_WEBHOOK,
        retries=3,
        transport=flaky_transport,
        sleep=sleeps.append,
    )
    assert notifier.send_text("retry ok") is True
    assert attempts == 3
    assert sleeps == [1.0, 2.0]

    # HTTP 400 不重试
    client_err_calls = 0

    def bad_req_transport(
        url: str, body: bytes, headers: dict[str, str], timeout: float
    ) -> tuple[int, bytes]:
        nonlocal client_err_calls
        client_err_calls += 1
        raise urllib.error.HTTPError(url, 400, "Bad Request", {}, None)  # type: ignore[arg-type]

    n_400 = FeishuNotifier(
        SAMPLE_WEBHOOK, retries=3, transport=bad_req_transport, sleep=sleeps.append
    )
    assert n_400.send_text("bad req") is False
    assert client_err_calls == 1

    # 飞书业务错误码非 0 不重试
    biz_calls = 0

    def biz_err_transport(
        url: str, body: bytes, headers: dict[str, str], timeout: float
    ) -> tuple[int, bytes]:
        nonlocal biz_calls
        biz_calls += 1
        return 200, b'{"code": 19021, "msg": "sign match fail"}'

    n_biz = FeishuNotifier(
        SAMPLE_WEBHOOK, retries=3, transport=biz_err_transport, sleep=sleeps.append
    )
    assert n_biz.send_card("测试", "内容") is False
    assert biz_calls == 1

    # 不支持的消息类型直接返回 False
    assert n_biz.send("unknown_type", "x") is False
    assert biz_calls == 1

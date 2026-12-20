"""Pytest 共享夹具与最小 AstrBot 桩模块。

仅在当前环境未安装 ``astrbot`` 时向 ``sys.modules`` 注入轻量桩，
避免单元测试对完整 AstrBot 运行时产生强依赖，同时不影响容器内真实环境。
"""

from __future__ import annotations

import importlib.util
import logging
import sys
import types
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest


def _install_astrbot_stubs() -> None:
    """若环境中缺失 ``astrbot``，注入最小可用桩模块（绝不覆盖已安装模块）。"""
    if "astrbot" in sys.modules or importlib.util.find_spec("astrbot") is not None:
        return

    astrbot_pkg = types.ModuleType("astrbot")
    astrbot_pkg.__path__ = []

    # ---- astrbot.api ----
    api_mod = types.ModuleType("astrbot.api")
    api_mod.__path__ = []

    class AstrBotConfig(dict):  # type: ignore[type-arg]
        """AstrBot 插件配置字典桩。"""

        def save_config(self) -> None:
            return None

    api_mod.logger = logging.getLogger("astrbot.test")
    api_mod.AstrBotConfig = AstrBotConfig

    # ---- astrbot.api.message_components ----
    comp_mod = types.ModuleType("astrbot.api.message_components")

    @dataclass
    class Plain:
        text: str = ""

    @dataclass
    class At:
        qq: int | str = 0
        name: str = ""

    @dataclass
    class Reply:
        id: str = ""

    @dataclass
    class Image:
        file: str | bytes = ""
        url: str = ""

        @classmethod
        def fromBytes(cls, data: bytes) -> Image:  # noqa: N802
            return cls(file=data)

        @classmethod
        def fromFileSystem(cls, path: str) -> Image:  # noqa: N802
            return cls(file=str(path))

        @classmethod
        def fromURL(cls, url: str) -> Image:  # noqa: N802
            return cls(url=url)

    comp_mod.Plain = Plain
    comp_mod.At = At
    comp_mod.Reply = Reply
    comp_mod.Image = Image

    # ---- astrbot.api.event ----
    event_mod = types.ModuleType("astrbot.api.event")

    @dataclass
    class MessageChain:
        chain: list[Any] = field(default_factory=list)

        def message(self, text: str) -> MessageChain:
            self.chain.append(Plain(text))
            return self

        def file_image(self, path: str) -> MessageChain:
            self.chain.append(Image.fromFileSystem(path))
            return self

        def url_image(self, url: str) -> MessageChain:
            self.chain.append(Image.fromURL(url))
            return self

        def at(self, name: str, qq: int | str) -> MessageChain:
            self.chain.append(At(qq=qq, name=name))
            return self

    class AstrMessageEvent:
        """最小消息事件桩。"""

        def __init__(
            self,
            message_str: str = "",
            *,
            unified_msg_origin: str = "aiocqhttp:GroupMessage:10001",
            group_id: str = "10001",
            sender_id: str = "20001",
            is_admin: bool = False,
        ) -> None:
            self.message_str = message_str
            self.unified_msg_origin = unified_msg_origin
            self._group_id = group_id
            self._sender_id = sender_id
            self._is_admin = is_admin

        def get_message_str(self) -> str:
            return self.message_str

        def get_group_id(self) -> str:
            return self._group_id

        def get_sender_id(self) -> str:
            return self._sender_id

        def is_admin(self) -> bool:
            return self._is_admin

        def plain_result(self, text: str) -> MessageChain:
            return MessageChain(chain=[Plain(text)])

        def chain_result(self, chain: list[Any]) -> MessageChain:
            return MessageChain(chain=list(chain))

    def _passthrough_decorator(*_args: Any, **_kwargs: Any) -> Any:
        def _wrap(fn: Any) -> Any:
            return fn

        return _wrap

    filter_ns = types.SimpleNamespace(
        EventMessageType=types.SimpleNamespace(
            ALL="all",
            GROUP_MESSAGE="group",
            PRIVATE_MESSAGE="private",
        ),
        PermissionType=types.SimpleNamespace(ADMIN="admin", MEMBER="member"),
        command=_passthrough_decorator,
        command_group=_passthrough_decorator,
        event_message_type=_passthrough_decorator,
        llm_tool=_passthrough_decorator,
        on_llm_request=_passthrough_decorator,
        on_llm_response=_passthrough_decorator,
        platform_adapter_type=_passthrough_decorator,
        permission_type=_passthrough_decorator,
        regex=_passthrough_decorator,
    )

    event_mod.AstrMessageEvent = AstrMessageEvent
    event_mod.MessageChain = MessageChain
    event_mod.filter = filter_ns

    # ---- astrbot.api.star ----
    star_mod = types.ModuleType("astrbot.api.star")

    class Context:
        """最小 AstrBot Context 桩。"""

        def __init__(self) -> None:
            self.sent_messages: list[tuple[str, Any]] = []

        async def send_message(self, unified_msg_origin: str, message_chain: Any) -> None:
            self.sent_messages.append((unified_msg_origin, message_chain))

        def get_using_provider(self, umo: str | None = None) -> Any:
            return None

        def get_all_providers(self) -> list[Any]:
            return []

        def get_provider_by_id(self, provider_id: str) -> Any:
            return None

    class Star:
        """最小 AstrBot Star 基类桩。"""

        def __init__(self, context: Any = None) -> None:
            self.context = context

        async def terminate(self) -> None:
            return None

    def register(*_args: Any, **_kwargs: Any) -> Any:
        def _wrap(cls: Any) -> Any:
            return cls

        return _wrap

    star_mod.Context = Context
    star_mod.Star = Star
    star_mod.register = register

    # ---- astrbot.api.provider ----
    provider_mod = types.ModuleType("astrbot.api.provider")

    @dataclass
    class ProviderRequest:
        prompt: str = ""
        system_prompt: str = ""

    @dataclass
    class LLMResponse:
        completion_text: str = ""

    provider_mod.ProviderRequest = ProviderRequest
    provider_mod.LLMResponse = LLMResponse

    # ---- astrbot.core.utils.astrbot_path ----
    core_mod = types.ModuleType("astrbot.core")
    core_mod.__path__ = []
    utils_mod = types.ModuleType("astrbot.core.utils")
    utils_mod.__path__ = []
    path_mod = types.ModuleType("astrbot.core.utils.astrbot_path")
    path_mod.get_astrbot_data_path = lambda: str(Path(__file__).resolve().parent.parent / "data")

    # 挂载层级关系
    astrbot_pkg.api = api_mod
    astrbot_pkg.core = core_mod
    api_mod.event = event_mod
    api_mod.star = star_mod
    api_mod.message_components = comp_mod
    api_mod.provider = provider_mod
    core_mod.utils = utils_mod
    utils_mod.astrbot_path = path_mod

    for name, module in (
        ("astrbot", astrbot_pkg),
        ("astrbot.api", api_mod),
        ("astrbot.api.event", event_mod),
        ("astrbot.api.star", star_mod),
        ("astrbot.api.message_components", comp_mod),
        ("astrbot.api.provider", provider_mod),
        ("astrbot.core", core_mod),
        ("astrbot.core.utils", utils_mod),
        ("astrbot.core.utils.astrbot_path", path_mod),
    ):
        sys.modules.setdefault(name, module)


_install_astrbot_stubs()


@pytest.fixture
def fixtures_dir() -> Path:
    """指向仓库 ``tests/fixtures`` 目录。"""
    return Path(__file__).resolve().parent / "fixtures"


@pytest.fixture
def tmp_data_dir(tmp_path: Path) -> Path:
    """隔离的临时插件数据目录。"""
    data_dir = tmp_path / "cs2_results_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir

"""wechatauto —— Windows版本微信客户端（非网页版）自动化。

基于 UIAutomation 技术驱动当前微信4.x客户端，可实现简单的发送、
接收微信消息，编写简单的微信机器人。
"""

from __future__ import annotations

from .wx import WeChat, Chat, Listener
from .param import WxParam, WxResponse, PROJECT_NAME
from .logger import wxlog
from . import rhythm
from .moment import Moment, MomentDB
from .moment_observer import MomentObserver
from .db import WeChatDB, GroupMemberWatcher, auto_detect_db_dir, list_accounts
from .media import MediaDownloader
from .auto_download import AutoFileDownloader
from .recall import RecallGuard
from .guia import (
    WeChatGUI,
    quick_send,
    quick_send_file,
    quick_send_image,
    quick_reply,
    WinInput,
    ScreenOCR,
)
from .exceptions import (
    NetWorkError,
    WechatautoError,
    WechatautoNoteLoadTimeoutError,
    WechatautoUINotFoundError,
    WechatautoNotLoggedInError,
)
from .utils.lock import LockManager, uilock
from .msgs import (
    Message,
    BaseMessage,
    HumanMessage,
    TextMessage,
    ImageMessage,
    VideoMessage,
    VoiceMessage,
    FileMessage,
    QuoteMessage,
    LinkMessage,
    LocationMessage,
    PersonalCardMessage,
    OtherMessage,
    SystemMessage,
    FriendMessage,
    SelfMessage,
    parse_msg,
)

__version__ = "1.3.0.12"

__all__ = [
    "WeChat",
    "Chat",
    "Listener",
    "WeChatDB",
    "GroupMemberWatcher",
    "auto_detect_db_dir",
    "list_accounts",
    "MediaDownloader",
    "RecallGuard",
    "WeChatGUI",
    "quick_send",
    "quick_send_file",
    "quick_send_image",
    "quick_reply",
    "WinInput",
    "ScreenOCR",
    "WxParam",
    "WxResponse",
    "wxlog",
    "Moment",
    "MomentDB",
    "MomentObserver",
    "rhythm",
    "LockManager",
    "uilock",
    "WechatautoError",
    "NetWorkError",
    "WechatautoUINotFoundError",
    "WechatautoNoteLoadTimeoutError",
    "WechatautoNotLoggedInError",
    "Message",
    "BaseMessage",
    "HumanMessage",
    "TextMessage",
    "ImageMessage",
    "VideoMessage",
    "VoiceMessage",
    "FileMessage",
    "QuoteMessage",
    "LinkMessage",
    "LocationMessage",
    "PersonalCardMessage",
    "OtherMessage",
    "SystemMessage",
    "FriendMessage",
    "SelfMessage",
    "parse_msg",
    "PROJECT_NAME",
    "__version__",
]

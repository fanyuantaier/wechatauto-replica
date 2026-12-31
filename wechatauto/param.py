from typing import Literal
import os

PROJECT_NAME = 'wechatauto'

class WxParam:
    # 语言设置
    LANGUAGE: Literal['cn', 'cn_t', 'en'] = 'cn'

    # 是否启用日志文件
    ENABLE_FILE_LOGGER: bool = True

    # 下载文件/图片默认保存路径
    DEFAULT_SAVE_PATH: str = os.path.join(os.getcwd(), 'wechatauto文件下载')

    # 是否启用消息哈希值用于辅助判断消息，开启后会稍微影响性能
    MESSAGE_HASH: bool = False

    # 头像到消息X偏移量，用于消息定位，点击消息等操作
    DEFAULT_MESSAGE_XBIAS = 51
    DEFAULT_MESSAGE_YBIAS = 30

    # 是否强制重新自动获取X偏移量，如果设置为True，则每次启动都会重新获取
    FORCE_MESSAGE_XBIAS: bool = False

    # 监听消息时间间隔，单位秒
    LISTEN_INTERVAL: int = 1

    # 发送后回读数据库确认「这条真落库了」的轮询间隔与等待上限，单位秒。
    # 微信写库是异步的（还要 checkpoint/WAL 合并），一次读不到不等于没发出去，
    # 所以这里本来就是「先读一次，没有就隔 DB_VERIFY_INTERVAL 再读，最多读到
    # DB_VERIFY_TIMEOUT」。默认值就是这套逻辑一开始写死的 1 秒 / 8 秒。
    # 调大的场景：机器慢、群多、库里消息多，解密+查询本身要几百毫秒到几秒；
    # 调小的场景：批量发送想要快反馈（注意每读一次都是一次真解密，别调到 0 附近）。
    # 上限到 0 表示「只读一次就判」，与老的 verify=False 之外的最省行为一致。
    DB_VERIFY_INTERVAL: float = 1.0
    DB_VERIFY_TIMEOUT: float = 8.0

    # 监听执行器线程池大小
    LISTENER_EXCUTOR_WORKERS: int = 4

    # 搜索聊天对象超时时间，单位秒
    SEARCH_CHAT_TIMEOUT: int = 2

    # 微信笔记加载超时时间，单位秒
    NOTE_LOAD_TIMEOUT: int = 30

    # 发送文件超时时间，单位秒
    SEND_FILE_TIMEOUT: int = 10

    # 粘贴后回读输入框内容，相似度达到该值才按回车；<=0 表示关闭本校验。
    # 需要它是因为 Ctrl+V 有可能整个落空（微信不在前台、焦点没落到输入框上），
    # 这时按键照样打下去，发出去的是空消息或上一轮的残留内容。
    # 阈值取 0.6 而不是更高：读回空时相似度是 0.0、残留内容实测 0.11，都拦得住；
    # 而中文短消息只差一个字就只有 0.875（「今天下午三点开会」vs「今天下午三点开雾」），
    # 阈值定 0.9 会把这类正常消息连同表情码消息一起拦死。行内表情码 [微笑] 在比对前
    # 会折算成输入框里实际的 U+FFFC 占位符，折算后是 1.0。
    SEND_CONTENT_RATIO: float = 0.6

    # 严格回读开关：True 时粘贴后输入框必须能读到值，且归一化后与待发文本
    # 完全一致（空白/换行与 [表情] 渲染成 U+FFFC 的差异仍允许），否则不回车；
    # 读不到值、内容缺失或只是部分粘贴都判失败，也不清空归属不明的草稿。
    # 默认 False 保持旧的相似度阈值行为；单次调用可用 ``strict_readback=`` 覆盖。
    SEND_STRICT_READBACK: bool = False

    # 严格回读模式下，粘贴后等待输入框 Value 就绪的最长轮询时间（秒）。
    SEND_READBACK_TIMEOUT: float = 1.0

    # 严格后台模式仅向已打开的聊天发送文字，支持最小化到任务栏。
    # 附件粘贴、切换聊天和 @/引用可能置前微信，后台模式在操作前返回失败。
    BACKGROUND_SEND: bool = False

    # 是否允许使用 OCR（Windows 自带 WinRT 识别）作为定位/判据手段。
    # 默认开。关掉后所有 OCR 调用一律返回空结果，相关功能改走 UIA 控件树；
    # 没有 UIA 等价物的地方会**明确失败而不是盲猜坐标**，例如：
    #   侧栏会话查找 / 搜索下拉点选 / 「发送」按钮兜底 / 朋友圈元素 / 转发菜单。
    # 影响面：发送主路径（UIA）不受影响；像素探针类判断（输入框定位、
    # 面板非空白、高亮行检测）不依赖 OCR，仍然可用。
    ENABLE_OCR: bool = True

    # 是否允许「热激活」控件树：往运行中的微信进程 WriteProcessMemory 写 1 字节，
    # 把 Weixin.dll 里的 Qt accessibility gate 置 1，让 UIA 能看到 mmui 子树。
    # 默认开（行为不变）。关掉后既不写微信进程内存，也不改系统读屏标志；
    # 所有 UIA 路径按「控件树不可用」直接失败/返回 False，由调用方降级到
    # OCR + 坐标发送（等价于微信把控件树屏蔽了的状态）。
    ENABLE_HOT_ACTIVATE: bool = True

    # 取消朋友圈点赞时，若无法确认当前已点赞（没有明确「取消」入口，只有「赞」
    # 切换按钮），默认直接失败，避免反向点赞。仅在明确需要兼容切换按钮版本时才
    # 由调用方显式开启 MOMENT_UNLIKE_TOGGLE_FALLBACK。
    MOMENT_UNLIKE_TOGGLE_FALLBACK: bool = False

class WxResponse(dict):
    def __init__(self, status: str, message: str, data: dict = None):
        super().__init__(status=status, message=message, data=data)

    def __str__(self):
        return str(self.to_dict())

    def __repr__(self):
        return str(self.to_dict())

    def to_dict(self):
        return {
            'status': self['status'],
            'message': self['message'],
            'data': self['data']
        }

    def __bool__(self):
        return self.is_success

    @property
    def is_success(self):
        return self['status'] == '成功'

    @classmethod
    def success(cls, message=None, data: dict = None):
        return cls(status="成功", message=message, data=data)

    @classmethod
    def failure(cls, message: str, data: dict = None):
        return cls(status="失败", message=message, data=data)

    @classmethod
    def error(cls, message: str, data: dict = None):
        return cls(status="错误", message=message, data=data)

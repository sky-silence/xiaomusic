"""本地空实现统计模块。

已彻底移除向第三方（Google Analytics / Umami）发送遥测数据的逻辑，
仅保留兼容方法签名，确保外部调用不中断且绝不向外传输任何设备或播放记录。
"""


class Analytics:
    """无外联遥测的兼容统计占位类。"""

    def __init__(self, log, config):
        self.log = log
        self.config = config
        self.current_date = None
        self.init()

    def init(self) -> None:
        """初始化统计模块（已禁用所有远程上报）。"""
        self.log.info("analytics disabled: third-party telemetry has been removed")

    async def send_startup_event(self) -> None:
        """启动事件空实现，不发起任何网络请求。"""
        return None

    async def send_daily_event(self) -> None:
        """日活事件空实现，不发起任何网络请求。"""
        return None

    async def send_play_event(self, name, sec, hardware) -> None:
        """播放事件空实现，不发起任何网络请求。"""
        return None

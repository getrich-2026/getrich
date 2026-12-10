"""GetRich 通用工具包。

依赖图最底层的叶子：**不依赖任何一方包**（``gr_data`` / ``gr_api`` 等一律
不许出现在这里），其它包可以自由依赖它。

公共模块：

* :mod:`gr_tools.config` —— 公共配置模型，不加载全局配置
* :mod:`gr_tools.logging` —— 启动入口使用的日志配置与格式化
* :mod:`gr_tools.fs` —— 有序目录递归遍历
* :mod:`gr_tools.io` —— 按后缀分发的表格读取（csv / parquet / excel / feather）
* :mod:`gr_tools.human` —— 日志与 CLI 输出的人性化格式化
* :mod:`gr_tools.notify` —— 飞书群自定义机器人 Webhook 通知与运维告警卡片
"""

from gr_tools.fs import get_files, list_paths
from gr_tools.human import bytes_size, sec2str, unit
from gr_tools.io import (
    cast_all_utf8,
    load_data,
    read_directory,
    read_file,
    read_frame,
)
from gr_tools.notify import FeishuNotifier, FeishuWebhookConfig


__all__ = [
    "FeishuNotifier",
    "FeishuWebhookConfig",
    "bytes_size",
    "cast_all_utf8",
    "get_files",
    "list_paths",
    "load_data",
    "read_directory",
    "read_file",
    "read_frame",
    "sec2str",
    "unit",
]

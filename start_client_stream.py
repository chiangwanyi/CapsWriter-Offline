# coding: utf-8
"""
流式草稿预览版客户端启动入口（源码仓库专用）。

按住 CapsLock/X2 说话时，屏幕底部会显示实时识别草稿悬浮窗；
松手后最终结果仍由主引擎（Qwen3-ASR 等）识别并正常上屏。

用法（需先启动 start_server.py）：
    python start_client_stream.py

原理：本脚本仅设置环境变量 CAPSWRITER_STREAM_PREVIEW=1 后调用原客户端，
config_client.py 读取该变量开启预览。等价于发布版中的 start_client_stream.exe。
"""
import os
import sys

if __name__ == '__main__':
    # 必须在导入 config_client 之前设置，因为配置在导入时读取环境变量
    os.environ['CAPSWRITER_STREAM_PREVIEW'] = '1'

    from core.client import CapsWriterClient

    CapsWriterClient().start()

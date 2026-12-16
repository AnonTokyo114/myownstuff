"""Camera 的独立入口：Heliotis C4 intensity 预览窗口。

用法：
    python -m devicegui.camera_app

窗口和 Device Interface → Camera 启动的是同一个页面（HeliotisPage）。
SDK 调用在专属 worker 线程上执行，界面只收信号。
"""

import sys

from devicegui.base import run_device_app

if __name__ == "__main__":
    sys.exit(run_device_app("camera"))

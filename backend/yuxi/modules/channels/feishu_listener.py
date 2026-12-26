"""单个飞书长连接的 SDK 入口。父进程接收成功才向平台确认。"""

import json
import logging
import os
import sys
import threading
import time


def main():
    """连接丢失交由持租约的 worker 重建，禁止 SDK 自行重连。"""
    parent = os.getppid()

    def guard_parent():
        # worker 非正常终止没有机会清理子进程，不能让孤儿连接继续分走消息。
        while os.getppid() == parent:
            time.sleep(2)
        os._exit(1)

    threading.Thread(target=guard_parent, daemon=True).start()
    logging.disable(logging.CRITICAL)
    import lark_oapi as lark

    account, secret = json.loads(sys.stdin.readline())

    def receive(data):
        print(lark.JSON.marshal(data), flush=True)
        if sys.stdin.readline() != "ok\n":
            raise RuntimeError("消息未确认")

    class Listener(lark.ws.Client):
        async def _connect(self):
            await super()._connect()
            print("ready", flush=True)

        async def _receive_message_loop(self):
            try:
                await super()._receive_message_loop()
            finally:
                os._exit(1)

    dispatcher = lark.EventDispatcherHandler.builder("", "").register_p2_im_message_receive_v1(receive).build()
    Listener(account, secret, event_handler=dispatcher, auto_reconnect=False).start()


if __name__ == "__main__":
    main()

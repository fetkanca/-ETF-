#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
本地预览服务器（Python 标准库，无需安装依赖）

    python serve.py              # 默认 http://127.0.0.1:8000
    python serve.py --port 9000
    python serve.py --no-browser
"""

from __future__ import annotations

import argparse
import functools
import http.server
import os
import socketserver
import sys
import threading
import webbrowser

ROOT = os.path.dirname(os.path.abspath(__file__))


class Handler(http.server.SimpleHTTPRequestHandler):
    def end_headers(self):
        # 便于改完数据后刷新即可看到，避免缓存
        self.send_header("Cache-Control", "no-store, must-revalidate")
        self.send_header("Pragma", "no-cache")
        super().end_headers()

    def log_message(self, fmt, *args):  # 静默掉逐条请求日志
        pass


def main():
    parser = argparse.ArgumentParser(description="本地预览 ETF 看板")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()

    if not os.path.exists(os.path.join(ROOT, "data", "data.json")):
        print("提示：还没有 data/data.json，先运行 python fetch.py --demo 预览效果。\n")

    handler = functools.partial(Handler, directory=ROOT)
    port = args.port
    for _ in range(20):
        try:
            httpd = socketserver.TCPServer((args.host, port), handler)
            break
        except OSError:
            port += 1
    else:
        print("找不到可用端口。")
        return 1

    url = f"http://{args.host}:{port}/"
    print(f"预览地址：{url}    （Ctrl+C 退出）")
    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出。")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

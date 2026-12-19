# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""离线同步流程中的确定性操作顺序。保留真实后台线程 和主线程信号派发。"""

from PySide6.QtCore import QEventLoop, QTimer

from mangaproof.ui.poprako_worker import RequestWorker


def start_and_wait(worker):
    loop = QEventLoop()
    timer = QTimer(loop)
    timer.setSingleShot(True)
    timer.timeout.connect(loop.quit)
    worker.finished.connect(loop.quit)
    timer.start(3000)
    RequestWorker.start(worker)
    loop.exec()
    assert timer.isActive(), "离线请求超时"

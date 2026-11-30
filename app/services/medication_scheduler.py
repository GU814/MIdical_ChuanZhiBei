"""
用药提醒后台调度器 - 周期扫描到期的用药提醒任务

为什么需要它:
`medication_reminders` 里的任务是「计划在未来某个时点发送」的,必须有人
按时间推进它们。项目没有引入 APScheduler/Celery 之类的外部依赖,也没有
独立的 worker 进程,因此用一条守护线程在应用进程内做游标式扫描 ——
与 main.py 里已有的 L2 模型预热线程是同一种做法,不新增任何依赖。

边界(必须如实了解,不能对外宣称成别的):
- 只在**后端进程存活期间**生效。后端停了,提醒不会发(重启后会补处理
  积压的到期任务,但不会追溯补发已经错过很久的)。
- 单进程 uvicorn 下只有一条线程;若将来用多 worker 部署,多个进程会
  同时扫描 —— 由于任务状态是「先查 pending 再标记」的单行更新,
  极端并发下可能重复发送一次。当前部署形态(单 worker)不受影响,
  真要多 worker 时应改为数据库行锁或独立 worker。
- 站内提醒(wx 模板未配置时)不需要真正外发:任务到点即标记完成,
  用户在小程序「我的用药」里看到待办。这样不会出现「系统说已提醒、
  用户其实没收到」的情况。
"""

import asyncio
import logging
import threading

import config
from app.services import medication_service

logger = logging.getLogger(__name__)

_stop_event = threading.Event()
_thread: threading.Thread = None
_start_lock = threading.Lock()

DEFAULT_INTERVAL_SECONDS = 60


def _interval() -> int:
    try:
        return max(15, int(getattr(config, "MEDICATION_REMINDER_INTERVAL_SECONDS", 60) or 60))
    except (TypeError, ValueError):
        return DEFAULT_INTERVAL_SECONDS


def _loop(interval: int):
    # 启动后先跑一轮:重启场景下积压的到期任务不必等第一个周期
    while True:
        try:
            asyncio.run(medication_service.dispatch_due_reminders())
        except Exception as e:  # 线程绝不能因单次异常退出
            logger.warning(f"[medication-scheduler] 本轮处理失败: {e}")
        if _stop_event.wait(interval):
            break
    logger.info("[medication-scheduler] 已停止")


def start():
    """启动调度线程(幂等:重复调用只会有一次生效)。"""
    global _thread
    if not getattr(config, "MEDICATION_REMINDER_ENABLED", True):
        logger.info("[medication-scheduler] 未启用(MEDICATION_REMINDER_ENABLED=false)")
        return
    with _start_lock:
        if _thread and _thread.is_alive():
            return
        _stop_event.clear()
        _thread = threading.Thread(
            target=_loop, args=(_interval(),), name="medication-reminder", daemon=True
        )
        _thread.start()
        logger.info(f"[medication-scheduler] 已启动,扫描间隔 {_interval()}s")


def stop():
    """请求线程退出(主要供测试/优雅关闭使用)。"""
    _stop_event.set()


def is_running() -> bool:
    return bool(_thread and _thread.is_alive())

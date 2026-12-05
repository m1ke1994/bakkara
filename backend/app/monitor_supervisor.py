"""Supervise only the read-only browser observer; independent from HTTP clients."""
from __future__ import annotations

import asyncio
import logging
import os
import time
from threading import Event, Thread

log = logging.getLogger(__name__)
ACCESS = frozenset(("AUTHORIZED", "TEMPORARILY_UNCONFIRMED", "PUBLIC_VIEW"))
BLOCKED = frozenset(("ACCESS_DENIED", "AUTH_LOST"))


def resource_usage():
    count = 0
    try:
        with os.scandir("/proc") as entries:
            for entry in entries:
                if entry.name.isdigit():
                    try:
                        with open(f"/proc/{entry.name}/comm", encoding="utf-8") as f:
                            name = f.read().lower()
                        count += int("chrome" in name or "chromium" in name)
                    except OSError:
                        pass
    except OSError:
        pass
    memory = None
    for path in ("/sys/fs/cgroup/memory.current", "/sys/fs/cgroup/memory/memory.usage_in_bytes"):
        try:
            with open(path, encoding="ascii") as f:
                memory = int(f.read())
            # Match Docker's working-set metric: reclaimable inactive file
            # cache must not trigger a restart of a healthy browser.
            stat_path = os.path.join(os.path.dirname(path), "memory.stat")
            cache_key = "inactive_file" if path.endswith("memory.current") else "total_inactive_file"
            try:
                with open(stat_path, encoding="ascii") as f:
                    counters = dict(line.split() for line in f if line.strip())
                cache = int(counters.get(cache_key, "0"))
                memory -= max(0, min(memory, cache))
            except (OSError, ValueError):
                pass
            break
        except (OSError, ValueError):
            pass
    return count, memory


class MonitorSupervisor:
    def __init__(self, browser, archive_loader, *, tick=10, stale=300, recycle=1800,
                 hard_timeout=240, process_limit=25, memory_mib=3072, exit_process=os._exit):
        self.browser = browser
        self.archive_loader = archive_loader
        self.tick, self.stale, self.recycle = tick, stale, recycle
        self.hard_timeout, self.process_limit = hard_timeout, process_limit
        self.memory_limit = memory_mib * 1024 * 1024
        self.exit_process = exit_process
        self.heartbeat = time.monotonic()
        self.stop_event = Event()
        self.guard = None
        self.task = None
        self.archive = None
        self.archive_error = None
        self.archive_updated_at = None
        self.last_id = None
        self.last_progress = time.monotonic()
        self.context_started = None
        self.restarts = 0
        self.status = "STARTING"
        self.detail = "Запускается автономное наблюдение"
        self.last_error = None
        self.retry_at = 0.0
        self.failures = 0
        self.last_archive_read = 0.0
        self.archive_interval = 20

    @staticmethod
    def alive(task):
        return task is not None and not task.done()

    def start_guard(self):
        # Independent thread covers a stuck event loop or cancellation-resistant
        # browser close. Docker restarts an exited process, not merely unhealthy one.
        self.stop_event.clear()
        def guard():
            while not self.stop_event.wait(5):
                if time.monotonic() - self.heartbeat > self.hard_timeout:
                    log.critical("Supervisor heartbeat expired; exiting for Docker restart")
                    self.exit_process(1)
                    return
        self.guard = Thread(target=guard, daemon=True, name="observer-deadman")
        self.guard.start()

    async def load_archive(self):
        try:
            data = await asyncio.wait_for(asyncio.to_thread(self.archive_loader), 30)
            self.archive = data
            self.archive_error = None
            self.archive_updated_at = time.time()
            new_id = data.get("last_game_id")
            if new_id is not None and new_id != self.last_id:
                self.last_id = new_id
                self.last_progress = time.monotonic()
                self.failures = 0
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.archive_error = type(exc).__name__
            log.exception("Archive read failed")
        finally:
            self.last_archive_read = time.monotonic()

    async def restart_browser(self, reason):
        self.status, self.detail = "RECOVERING", reason
        self.heartbeat = time.monotonic()
        log.warning("Observer recovery: %s", reason)
        try:
            await asyncio.wait_for(self.browser.stop(), 60)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Never start another persistent Chromium while an old context
            # may still own the profile. Let init + Docker clean the process.
            log.exception("Browser shutdown failed; restarting service process")
            self.exit_process(1)
            return
        for name in ("_lifecycle_states", "_outcome_conflicts"):
            value = getattr(self.browser, name, None)
            if value is not None:
                value.clear()
        self.context_started = None
        self.restarts += 1
        self.retry_at = time.monotonic() + min(120, 5 * 2 ** min(self.failures, 5))
        self.failures += 1
        if self.failures >= 5:
            log.error("Repeated recovery without confirmed progress; restarting service process")
            self.exit_process(1)

    async def tick_once(self):
        now = time.monotonic()
        if now - self.last_archive_read >= self.archive_interval or self.archive is None:
            await self.load_archive()
        self.heartbeat = time.monotonic()
        now = self.heartbeat
        browser = self.browser
        if browser.context is None:
            if now < self.retry_at:
                self.status = "RECOVERING"
                return
            self.status, self.detail = "STARTING", "Открываем Chromium"
            await asyncio.wait_for(browser.start(), 90)
            if browser.context is None:
                self.failures += 1
                self.retry_at = time.monotonic() + min(120, 5 * 2 ** min(self.failures, 5))
                self.status, self.detail = "RECOVERING", "Chromium не запустился; повторим запуск"
                if self.failures >= 5:
                    log.error("Repeated Chromium launch failures; restarting service process")
                    self.exit_process(1)
                return
            self.context_started = self.last_progress = time.monotonic()
            return
        if browser.page is None or browser.page.is_closed() or not self.alive(browser.monitor_task):
            await self.restart_browser("Закрыта страница или завершилась задача авторизации")
            return
        if browser.authorization in BLOCKED:
            self.status, self.detail = "ACCESS_REQUIRED", browser.diagnostic
            # Explicit refusal or login page: do not circumvent access controls.
            # Auth monitor keeps checking this existing page.
            self.last_progress = now
            return
        if browser.authorization not in ACCESS:
            self.status, self.detail = "WAITING_ACCESS", browser.diagnostic
            if now - (self.context_started or now) >= self.stale:
                await self.restart_browser("Длительная техническая ошибка проверки страницы")
            return
        if not self.alive(browser.observation_task):
            if browser.observation_task is not None:
                await self.restart_browser("Задача сканирования неожиданно завершилась")
                return
            await asyncio.wait_for(browser.start_observation(), 45)
            self.last_progress = time.monotonic()
            self.status, self.detail = "STARTING", "Начато сканирование"
            return
        if now - self.last_progress >= self.stale:
            await self.restart_browser("Давно нет новой подтверждённой раздачи")
            return
        count, memory = await asyncio.to_thread(resource_usage)
        age = now - (self.context_started or now)
        exhausted = count >= self.process_limit or (memory is not None and memory >= self.memory_limit)
        if exhausted or age >= self.recycle:
            # Prefer a completed hand / safe waiting boundary; never defer a
            # resource emergency, or a planned recycle by more than 120 sec.
            safe = browser.observation_status in {"SAVED", "WAITING_FOR_GAME"}
            if exhausted or safe or age >= self.recycle + 120:
                await self.restart_browser("Лимит ресурсов Chromium" if exhausted else "Плановое обновление Chromium")
                return
        self.status, self.detail = "RUNNING", browser.observation_diagnostic

    async def run(self):
        self.start_guard()
        try:
            while True:
                self.heartbeat = time.monotonic()
                try:
                    await self.tick_once()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self.last_error = type(exc).__name__
                    log.exception("Observer supervisor iteration failed")
                    await self.restart_browser("Технический сбой наблюдателя")
                self.heartbeat = time.monotonic()
                await asyncio.sleep(self.tick)
        finally:
            self.stop_event.set()

    async def shutdown(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        await asyncio.wait_for(self.browser.stop(), 60)

    def snapshot(self):
        now = time.monotonic()
        return {"status": self.status, "detail": self.detail, "restarts": self.restarts,
                "observer_alive": self.alive(self.browser.observation_task),
                "auth": self.browser.authorization, "archive_error": self.archive_error,
                "archive_updated_at": self.archive_updated_at,
                "seconds_without_new_game": round(now-self.last_progress),
                "last_error": self.last_error}

    def healthy(self):
        return (self.alive(self.task) and time.monotonic()-self.heartbeat < self.hard_timeout
                and self.status == "RUNNING" and self.alive(self.browser.observation_task)
                and self.archive_error is None and self.archive is not None
                and time.monotonic()-self.last_progress < self.stale)

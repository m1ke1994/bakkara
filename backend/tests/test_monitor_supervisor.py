import asyncio
import time
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from app.monitor_supervisor import MonitorSupervisor


class FakeTask:
    def __init__(self, done=False): self.finished=done
    def done(self): return self.finished


class FakeBrowser:
    def __init__(self):
        self.context=None
        self.page=None
        self.monitor_task=None
        self.observation_task=None
        self.authorization='UNKNOWN'
        self.diagnostic='test'
        self.observation_status='WAITING_FOR_GAME'
        self.observation_diagnostic='test'
        self.started=self.stopped=self.scans=0
    async def start(self):
        self.started+=1
        self.context=object()
        self.page=SimpleNamespace(is_closed=lambda:False)
        self.monitor_task=FakeTask()
        self.authorization='PUBLIC_VIEW'
    async def start_observation(self):
        self.scans+=1
        self.observation_task=FakeTask()
    async def stop(self):
        self.stopped+=1
        self.context=self.page=self.monitor_task=self.observation_task=None


class SupervisorTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.browser=FakeBrowser()
        self.data={'last_game_id':'100'}
        self.exits=[]
        self.s=MonitorSupervisor(self.browser,lambda:dict(self.data),exit_process=self.exits.append)
        self.resources=patch('app.monitor_supervisor.resource_usage',return_value=(5,1000))
        self.resources.start()
        self.addCleanup(self.resources.stop)

    async def start(self):
        await self.s.tick_once()
        await self.s.tick_once()
        await self.s.tick_once()

    async def test_auto_starts_without_ui(self):
        await self.start()
        self.assertEqual((self.browser.started,self.browser.scans,self.s.status),(1,1,'RUNNING'))

    async def test_dead_observer_restarts_and_resumes(self):
        await self.start()
        self.browser.observation_task.finished=True
        await self.s.tick_once()
        self.assertEqual(self.browser.stopped,1)
        self.s.retry_at=0
        await self.start()
        self.assertEqual((self.browser.started,self.browser.scans,self.s.status),(2,2,'RUNNING'))

    async def test_stalled_without_new_game_recycles(self):
        await self.start()
        self.s.last_progress=time.monotonic()-301
        await self.s.tick_once()
        self.assertEqual(self.s.status,'RECOVERING')
        self.assertEqual(self.browser.stopped,1)

    async def test_blocked_access_does_not_force_navigation(self):
        await self.start()
        self.browser.authorization='ACCESS_DENIED'
        self.s.last_progress=time.monotonic()-1000
        await self.s.tick_once()
        self.assertEqual((self.s.status,self.browser.stopped),('ACCESS_REQUIRED',0))

    async def test_closed_page_recycles(self):
        await self.start()
        self.browser.page.is_closed=lambda: True
        await self.s.tick_once()
        self.assertEqual(self.browser.stopped,1)

    async def test_resource_limit_recycles(self):
        await self.start()
        with patch('app.monitor_supervisor.resource_usage',return_value=(100,1000)):
            await self.s.tick_once()
        self.assertEqual(self.browser.stopped,1)

    async def test_read_new_id_resets_progress(self):
        await self.start()
        self.s.last_progress=time.monotonic()-400
        self.data['last_game_id']='101'
        await self.s.load_archive()
        self.assertLess(time.monotonic()-self.s.last_progress,1)
        self.assertEqual(self.s.last_id,'101')

    async def test_failed_browser_stop_requests_process_restart(self):
        await self.start()
        async def fail(): raise RuntimeError('broken driver')
        self.browser.stop=fail
        await self.s.restart_browser('test')
        self.assertEqual(self.exits,[1])


if __name__ == '__main__':
    unittest.main()

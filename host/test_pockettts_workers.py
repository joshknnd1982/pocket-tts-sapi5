"""Tests for pockettts_workers.

    python host\\test_pockettts_workers.py

Only the standard library is needed, so the same file runs under the bundled
runtime:  runtime\\python.exe host\\test_pockettts_workers.py
"""

import gc
import logging
import os
import sys
import threading
import unittest
import weakref

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from pockettts_workers import TorchWorker   # noqa: E402


def in_new_thread(work):
    """Run `work` on a thread that ends, as the host's connections do."""
    results = []
    thread = threading.Thread(target=lambda: results.append(work()))
    thread.start()
    thread.join(10)
    return results[0]


class Worker(unittest.TestCase):
    def setUp(self):
        self.prepared = []
        self.worker = TorchWorker(
            "test", prepare=lambda: self.prepared.append(threading.get_ident()))

    def test_every_job_runs_on_one_thread(self):
        idents = {in_new_thread(lambda: self.worker.call(threading.get_ident))
                  for _ in range(20)}
        self.assertEqual(len(idents), 1)
        self.assertEqual(self.prepared, list(idents))

    def test_threads_do_not_pile_up(self):
        self.worker.submit(lambda: None).wait(10)
        before = threading.active_count()
        for _ in range(50):
            in_new_thread(lambda: self.worker.call(lambda: None))
        self.assertEqual(threading.active_count(), before)

    def test_jobs_run_in_order(self):
        seen = []
        jobs = [self.worker.submit(lambda n=n: seen.append(n))
                for n in range(100)]
        self.assertTrue(jobs[-1].wait(10))
        self.assertEqual(seen, list(range(100)))

    def test_an_error_reaches_the_caller_and_the_worker_goes_on(self):
        def fail():
            raise ValueError("no such voice")
        with self.assertRaisesRegex(ValueError, "no such voice"):
            self.worker.submit(fail).result()
        self.assertEqual(self.worker.submit(lambda: 7).result(), 7)

    def test_a_job_can_call_its_own_worker(self):
        job = self.worker.submit(lambda: self.worker.call(lambda: 7))
        self.assertTrue(job.wait(10), "the worker waits for itself")
        self.assertEqual(job.result(), 7)

    def test_a_permanent_thread_runs_the_work_itself(self):
        other = TorchWorker("other", prepare=lambda: None)
        here = threading.get_ident()    # the main thread
        self.assertEqual(self.worker.call(threading.get_ident), here)
        idents = self.worker.submit(lambda: (
            threading.get_ident(), other.call(threading.get_ident))).result()
        self.assertEqual(idents[0], idents[1])

    def test_waiting_can_time_out(self):
        release = threading.Event()
        job = self.worker.submit(release.wait)
        self.assertFalse(job.wait(0.05))
        release.set()
        self.assertTrue(job.wait(10))

    def test_finished_work_is_let_go(self):
        class Big:
            pass
        big = Big()
        gone = weakref.ref(big)
        self.worker.submit(lambda held=big: held).wait(10)
        del big
        self.worker.submit(lambda: None).wait(10)
        gc.collect()
        self.assertIsNone(gone())

    def test_a_failed_preparation_is_tried_again(self):
        attempts = []

        def prepare():
            attempts.append(1)
            if len(attempts) == 1:
                raise ImportError("torch is not there yet")
        worker = TorchWorker("late", prepare=prepare)
        logging.disable(logging.CRITICAL)
        try:
            self.assertEqual(
                [worker.submit(lambda: 7).result() for _ in range(3)],
                [7, 7, 7])
        finally:
            logging.disable(logging.NOTSET)
        self.assertEqual(len(attempts), 2)


if __name__ == "__main__":
    unittest.main()

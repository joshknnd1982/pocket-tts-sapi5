"""Permanent threads for everything that runs torch.

torch's CPU kernels use the OpenMP runtime (libiomp5md.dll), which keeps a
team of worker threads for each thread that starts a parallel region, one
worker per processor core, less one. On Windows that team outlives the thread
it was made for: when the thread ends, its workers stay behind, asleep, until
the process ends, and so do the scratch buffers of the maths library (MKL).

The host used to run torch on new threads for every utterance, so it could
leave a team behind each time (issue #6: 48 threads grew to 164). pocket-tts
limits torch to one thread, but a new thread only picks that limit up at the
first kernel that asks for it, and kernels that do not ask (a sine, a matrix
product, a convolution) start a full team when they come first. Which kernel
that is depends on the processor, so some computers were spared the threads,
though not the memory.

So torch only ever runs on a TorchWorker, or on the main thread: a fixed
number of threads that live as long as the host, each limited to one OpenMP
thread before its first work.
"""

import logging
import queue
import threading

logger = logging.getLogger("pockettts_host")


def limit_torch_threads():
    """Hold the calling thread to one OpenMP and MKL thread, as pocket-tts
    does for the thread that imports it."""
    import torch
    torch.set_num_threads(1)


class Job:
    """One piece of work handed to a TorchWorker."""

    def __init__(self, work):
        self._work = work
        self._done = threading.Event()
        self._value = None
        self._error = None

    def _run(self):
        try:
            self._value = self._work()
        except BaseException as exc:   # noqa: BLE001
            self._error = exc
        finally:
            self._work = None   # it may hold on to large tensors
            self._done.set()

    def wait(self, timeout=None) -> bool:
        """Whether the work has ended, waiting up to `timeout` seconds."""
        return self._done.wait(timeout)

    def result(self):
        """The work's return value, once it has ended; raises what it
        raised."""
        self._done.wait()
        if self._error is not None:
            raise self._error
        return self._value


class TorchWorker:
    """A thread that runs the jobs it is given one after another and never
    ends. It starts with its first job."""

    _permanent = threading.local()

    def __init__(self, name, prepare=limit_torch_threads):
        self.name = name
        self._prepare = prepare     # run on the thread before its first job
        self._jobs = queue.SimpleQueue()
        self._start_lock = threading.Lock()
        self._thread = None

    @classmethod
    def on_permanent_thread(cls) -> bool:
        """Whether the calling thread may run torch itself."""
        return (getattr(cls._permanent, "yes", False)
                or threading.current_thread() is threading.main_thread())

    def submit(self, work) -> Job:
        """Queue `work`, a function without arguments, and return at once."""
        job = Job(work)
        with self._start_lock:
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._loop, name=self.name, daemon=True)
                self._thread.start()
        self._jobs.put(job)
        return job

    def call(self, work):
        """Run `work` and return its result. A thread that may run torch
        itself does so on the spot, so a job can use this without waiting
        for the worker it is running on."""
        if self.on_permanent_thread():
            return work()
        return self.submit(work).result()

    def _loop(self):
        TorchWorker._permanent.yes = True
        prepared = False
        while True:
            job = self._jobs.get()
            if not prepared:
                try:
                    self._prepare()
                    prepared = True
                except Exception:   # noqa: BLE001
                    # torch is missing or broken: the job says so itself.
                    logger.exception("could not prepare thread %s", self.name)
            job._run()
            del job     # and its result, while waiting for the next one

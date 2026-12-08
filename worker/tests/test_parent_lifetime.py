import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest


@unittest.skipUnless(sys.platform == 'linux', 'Linux parent-death contract')
class ParentLifetimeTests(unittest.TestCase):
    def test_supervisor_crash_kills_inference_child(self):
        with tempfile.TemporaryDirectory() as directory:
            pidfile=Path(directory)/'child.pid'
            program='''
from pathlib import Path
from types import SimpleNamespace
from t2i_worker.process import ProcessRunner
from test_execution import child
import sys
runner=ProcessRunner(SimpleNamespace(), 'worker', child)
def supervise(*args):
    path=Path(sys.argv[1]);temporary=path.with_suffix('.tmp')
    temporary.write_text(str(runner.last_pid));temporary.replace(path)
runner.run('task', {'prompt':'hang'}, supervise)
'''
            env={**os.environ,'PYTHONPATH':str(Path(__file__).resolve().parents[1])+os.pathsep+str(Path(__file__).resolve().parent)}
            parent=subprocess.Popen([sys.executable,'-c',program,str(pidfile)],env=env)
            child_pid=None
            try:
                deadline=time.monotonic()+5
                while not pidfile.exists() and time.monotonic()<deadline:time.sleep(.05)
                self.assertTrue(pidfile.exists())
                child_pid=int(pidfile.read_text())
                # Wait until spawn has bound the Linux parent-death signal.
                time.sleep(.3)
                parent.kill();parent.wait(timeout=2)
                deadline=time.monotonic()+3
                while time.monotonic()<deadline:
                    stat=Path('/proc')/str(child_pid)/'stat'
                    try:
                        if stat.read_text().split()[2]=='Z':break
                    except (FileNotFoundError, ProcessLookupError):
                        break  # Reaped between opening and reading /proc/<pid>/stat.
                    time.sleep(.05)
                else:self.fail('native inference survived supervisor SIGKILL')
            finally:
                if parent.poll() is None:parent.kill();parent.wait(timeout=2)
                if child_pid:
                    try:os.kill(child_pid,signal.SIGKILL)
                    except ProcessLookupError:pass

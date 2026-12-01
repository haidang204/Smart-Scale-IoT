"""Coordinate the kiosk CLI and data collector before either opens a camera."""
from contextlib import contextmanager
import fcntl
from pathlib import Path

ROOT = Path(__file__).resolve().parent
LOCK_PATH = ROOT / '.camera-session.lock'


class CameraBusyError(RuntimeError):
    pass


def running_main_pids(proc=Path('/proc'), root=ROOT):
    """Inspect script identity only; never read credentials or stop processes."""
    found = []
    for folder in Path(proc).iterdir():
        if not folder.name.isdigit():
            continue
        try:
            args = (folder/'cmdline').read_bytes().decode(errors='replace').split('\0')
            if not args or not Path(args[0]).name.startswith('python'):
                continue
            if not any(Path(arg).name == 'main.py' for arg in args if arg):
                continue
            cwd = (folder/'cwd').resolve(strict=True)
            if any((cwd/arg).resolve() == (root/'main.py').resolve()
                   for arg in args if arg and Path(arg).name == 'main.py'):
                found.append(int(folder.name))
        except PermissionError as exc:
            raise CameraBusyError('Cannot verify camera ownership; stop main and check process permissions') from exc
        except (FileNotFoundError, ProcessLookupError):
            continue
    return found


@contextmanager
def camera_session(*, collector=False, lock_path=LOCK_PATH, proc=Path('/proc')):
    if collector:
        pids = running_main_pids(proc)
        if pids:
            raise CameraBusyError(f'main.py is running (PID {pids}); stop it manually before collecting')
    with Path(lock_path).open('a') as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise CameraBusyError('Another kiosk or collector holds the camera session') from exc
        try:
            # Catch a pre-upgrade main that appeared while acquiring the lock.
            if collector and running_main_pids(proc):
                raise CameraBusyError('main.py started; camera collection refused')
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)

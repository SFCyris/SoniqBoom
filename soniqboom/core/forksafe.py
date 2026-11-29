"""Process starts without ``fork()`` for a Core-Foundation process (macOS).

Forking a process that has initialised Core Foundation (which this server
does the moment any outbound networking, Bonjour, or FSEvents watcher runs)
can crash the child between fork and exec in Network.framework's fork
handler — observed as a storm of ``Fatal Python error: Segmentation fault``
dumps whose crashing frame is ``subprocess.py:_execute_child`` under a
``ThreadPoolExecutor`` worker (219 dumps in one scan, 2026-07-02), and as
"crashed on child side of fork pre-exec" crash reports.  Every process the
server starts goes through this module:

``run()`` — ``subprocess.run`` for threads and start-up code.  CPython (3.12,
subprocess.py:1825) only takes the fork-free ``posix_spawn`` path when ALL of
these hold:

  * ``close_fds`` is False        (the default True forces the fork path)
  * ``cwd`` is None
  * ``preexec_fn`` is None, no ``pass_fds``/uid/gid/umask/session args
  * the executable contains a directory component (no bare PATH names)
  * no standard stream is bound to one of descriptors 0-2

On darwin ``run()`` does not rely on that path: its child is started by
``posix_spawn`` called directly (``_TightPopen``) with
``POSIX_SPAWN_CLOEXEC_DEFAULT`` — as uvloop's libuv does — so the child gets
its three standard streams and nothing else, whatever other threads have
open at that instant (a loop start's pipes, a socket being made); the GIL is
released during the call.  A bare program name is resolved on PATH
(``FileNotFoundError`` when it isn't there — never a fork to find out; the
child's ``argv[0]`` stays as given), and options that need a fork (a working
folder, a session, groups …) are refused.

``spawn()`` — ``asyncio.create_subprocess_exec`` for the event loop (every
renderer / probe / encoder).  The server's loop is uvloop
(``uvicorn[standard]``; the app bundles it): its libuv (1.48) already starts
processes with posix_spawn on macOS and ``POSIX_SPAWN_CLOEXEC_DEFAULT`` (a
working folder and a session of its own included; a fork only for
``preexec_fn`` / ``pass_fds``, which nothing here uses), so there ``spawn``
passes the start through untouched.  On the standard asyncio loop (tests,
``--loop asyncio``, a build without uvloop) it takes CPython's posix_spawn
path as ``run()`` does, and a start whose options still need a fork there (a
working folder, a session of its own) is started again when its child
crashed before it ran the program.

Known limit, standard asyncio loop only (not the server's): ``spawn`` there
takes CPython's posix_spawn path, which passes every descriptor not marked
close-on-exec — the sweep marks them first, but one another thread creates
in between (CPython sets close-on-exec just after creating a pipe or socket
on macOS) can still pass.

On non-darwin platforms both are plain passthroughs, but for the session
below.

A child's own children die with it.  Every process ``spawn`` starts, and
every ``run()`` with a ``timeout``, runs in a session (and process group) of
its own, and its ``kill()`` / ``terminate()`` / ``send_signal()`` — the
timeout's kill included — signal that whole group: a program that starts a
helper of its own (``uade123`` its ``uadecore``, a shell its pipeline) can't
leave that helper running when it is cut short.  ``uade123 -g`` on a tune
that never ends left ``uadecore`` spinning a core for good (GitHub #49).
These kills signal the group only while the child isn't reaped: once the
group is empty its id (the child's pid) may come back as another process's
group (``stream._kill_render_proc`` signals a group whose leader ended on
purpose: sidmix's branches outlive it).  Not on the standard asyncio loop on
macOS (tests, ``--loop asyncio``): a session there needs a fork (see above).
Such a child has left its caller's group, so what kills a whole group
reaches it otherwise: a scan worker is killed with ``kill_tree``, and the
server's stop ends the runs still going in its threads (``kill_runs``) —
Ctrl-C at a terminal no longer reaches them itself.

``spawn_pipe_stdout()`` — ``spawn()`` with stdout on a real pipe, for a
program that reopens ``/dev/stdout`` (uvloop's ``PIPE`` is a socketpair).
"""

from __future__ import annotations

import asyncio
import errno
import logging
import os
import shutil
import signal
import subprocess
import sys
import threading

log = logging.getLogger(__name__)

# Held while descriptors are made inheritable for a start (the scanner's
# forkserver relaunch, ``scanner._spawnv_passfds_nofork``), swept back to
# close-on-exec (``_cloexec_locked``), and around a ``run()`` start — none of
# these undoes or leaks into another half-way.
spawn_lock = threading.Lock()

# How often ``spawn`` starts a process that must fork again when its child
# crashed before it ran the program.
FORK_RETRIES = 3
# asyncio's returncode (-signal) of a process that crashed.
_CRASHED = frozenset(-int(getattr(signal, n)) for n in (
    "SIGSEGV", "SIGBUS", "SIGILL", "SIGABRT", "SIGTRAP", "SIGFPE", "SIGSYS") if hasattr(signal, n))
# How long a forked child that never ran its program is waited for: it is
# ending (CPython returned from the start because it exec'd or died) — its
# exit status arrives within milliseconds.  A live child whose command line
# can't be read (a setuid program) costs this much once.
_CRASH_WAIT_S = 0.25


# Every kwarg that silently disqualifies CPython's posix_spawn fast path
# (subprocess.py:1825).
_FORK_FORCING_KWARGS = (
    "cwd", "preexec_fn", "pass_fds", "start_new_session",
    "user", "group", "extra_groups", "umask", "process_group",
)


def _stdio_fd(v) -> "int | None":
    """The descriptor a standard-stream argument binds, None for PIPE /
    DEVNULL / None / STDOUT."""
    if isinstance(v, int):
        return v if v >= 0 else None
    fileno = getattr(v, "fileno", None)
    if fileno is not None:
        try:
            return fileno()
        except (OSError, ValueError):
            return None
    return None


def _needs_fork(kwargs) -> bool:
    """A start option CPython 3.12 only honours on its fork path is set
    (``cwd``, ``start_new_session``, a ``umask`` / ``process_group``, …), or
    a standard stream is bound to one of descriptors 0-2 (``stderr=STDOUT``
    with ``stdout`` inherited, ``stdout=sys.stderr`` …)."""
    for k in _FORK_FORCING_KWARGS:
        v = kwargs.get(k)
        if v is None or v is False or (k in ("umask", "process_group") and v == -1):
            continue
        if k in ("pass_fds", "extra_groups") and not v:
            continue
        return True
    if kwargs.get("stderr") == subprocess.STDOUT and kwargs.get("stdout") is None:
        return True
    return any((fd := _stdio_fd(kwargs.get(k))) is not None and fd <= 2
               for k in ("stdin", "stdout", "stderr"))


def _cloexec_locked() -> None:
    """Every descriptor above stderr marked close-on-exec (``spawn_lock``
    held): ``posix_spawn`` with ``close_fds=False`` passes on each one that
    isn't — Python's own are, a C library's may not be — and a long child
    must not hold the server's port or a pipe open once the server stopped.
    0.3 ms at 1,000 open descriptors uncontended; ``os.listdir`` gives up the
    GIL per entry, so busy Python threads stretch it (the uvloop path skips
    it)."""
    try:
        names = os.listdir("/dev/fd")
    except OSError:
        return
    for n in names:
        try:
            fd = int(n)
            if fd > 2 and os.get_inheritable(fd):
                os.set_inheritable(fd, False)
        except (ValueError, OSError):
            pass                            # the listing's own descriptor, closed meanwhile


def _cloexec_all() -> None:
    """``_cloexec_locked`` under ``spawn_lock``."""
    with spawn_lock:
        _cloexec_locked()


def _resolve(program: str, env=None) -> str:
    """``program`` with a directory (CPython's posix_spawn path needs one): a
    bare name is looked up on PATH — ``env``'s when given, as exec would —
    and FileNotFoundError raised when it isn't there, as the start would
    (without a fork to find out)."""
    if os.path.dirname(program):
        return program
    path = None if env is None else env.get("PATH", os.defpath)
    found = shutil.which(program, path=path)
    if not found:
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), program)
    return found


# posix_spawn flags (macOS <spawn.h>)
_POSIX_SPAWN_SETSIGDEF = 0x0004
_POSIX_SPAWN_SETSIGMASK = 0x0008
_POSIX_SPAWN_SETSID = 0x0400
_POSIX_SPAWN_CLOEXEC_DEFAULT = 0x4000
_libc = None


def _spawn_tight(executable: str, args, env, restore_signals: bool, stdio,
                 new_session: bool = False) -> int:
    """``posix_spawn`` of ``executable`` (macOS, via ctypes — ``os.posix_spawn``
    can't set ``POSIX_SPAWN_CLOEXEC_DEFAULT``): the child gets descriptors
    0-2 — ``stdio`` = ((fd or -1, 0), (…, 1), (…, 2)): each given one dup2'd
    there, an unset one inherited — and nothing else.  Signal mask emptied;
    SIGPIPE / SIGXFSZ to their defaults with ``restore_signals`` (as
    CPython's posix_spawn path).  ``new_session``: the child leads a session
    (and process group) of its own (``POSIX_SPAWN_SETSID``).  Returns the
    pid; OSError as the start's."""
    global _libc
    import ctypes
    if _libc is None:
        _libc = ctypes.CDLL(None, use_errno=True)
    c = _libc
    fa, attr = ctypes.c_void_p(), ctypes.c_void_p()        # opaque pointers on macOS
    if c.posix_spawn_file_actions_init(ctypes.byref(fa)) != 0:
        raise OSError(ctypes.get_errno(), "posix_spawn_file_actions_init failed")
    try:
        if c.posix_spawnattr_init(ctypes.byref(attr)) != 0:
            raise OSError(ctypes.get_errno(), "posix_spawnattr_init failed")
        try:
            for fd, target in stdio:
                if fd == -1 or fd == target:
                    err = c.posix_spawn_file_actions_addinherit_np(ctypes.byref(fa), target)
                else:
                    err = c.posix_spawn_file_actions_adddup2(ctypes.byref(fa), fd, target)
                if err:
                    raise OSError(err, os.strerror(err))
            none = ctypes.c_uint32(0)
            default = ctypes.c_uint32(0)
            if restore_signals:
                for name in ("SIGPIPE", "SIGXFSZ"):
                    n = getattr(signal, name, None)
                    if n is not None:
                        default.value |= 1 << (int(n) - 1)
            c.posix_spawnattr_setsigmask(ctypes.byref(attr), ctypes.byref(none))
            c.posix_spawnattr_setsigdefault(ctypes.byref(attr), ctypes.byref(default))
            flags = _POSIX_SPAWN_CLOEXEC_DEFAULT | _POSIX_SPAWN_SETSIGMASK | _POSIX_SPAWN_SETSIGDEF
            if new_session:
                flags |= _POSIX_SPAWN_SETSID
            c.posix_spawnattr_setflags(ctypes.byref(attr), ctypes.c_short(flags))
            argv = [os.fsencode(a) for a in args]
            envp = [os.fsencode(k) + b"=" + os.fsencode(v) for k, v in env.items()]
            c_argv = (ctypes.c_char_p * (len(argv) + 1))(*argv, None)
            c_envp = (ctypes.c_char_p * (len(envp) + 1))(*envp, None)
            pid = ctypes.c_int(0)
            err = c.posix_spawn(ctypes.byref(pid), os.fsencode(executable), ctypes.byref(fa),
                                ctypes.byref(attr), c_argv, c_envp)
            if err:
                raise OSError(err, os.strerror(err), executable)
            return pid.value
        finally:
            c.posix_spawnattr_destroy(ctypes.byref(attr))
    finally:
        c.posix_spawn_file_actions_destroy(ctypes.byref(fa))


def _signal_group(pid, returncode, sig) -> bool:
    """Signal ``sig`` to the process group child ``pid`` leads — only while
    the child isn't reaped (``returncode`` None: the pid, and the group's id,
    are still its).  False when it couldn't (the caller signals the child
    itself, as before)."""
    if returncode is not None or not isinstance(pid, int) or pid <= 0 or not hasattr(os, "killpg"):
        return False
    try:
        os.killpg(pid, sig)
        return True
    except (ProcessLookupError, PermissionError):
        return False


class _GroupPopen(subprocess.Popen):
    """``subprocess.Popen`` whose child leads a session of its own
    (``start_new_session``): ``kill`` / ``terminate`` / ``send_signal``
    signal its whole process group (see "A child's own children die with
    it" in the module docstring)."""

    def send_signal(self, sig):
        if not _signal_group(self.pid, self.returncode, sig):
            super().send_signal(sig)


class _TightPopen(_GroupPopen):
    """``subprocess.Popen`` whose child is started by ``_spawn_tight`` — its
    pipes, ``communicate``, ``wait`` are Popen's own; ``kill`` signals its
    group when it leads one (``_sb_session``).  Only what ``run()`` lets
    through reaches it (no working folder, groups, ``preexec_fn``,
    ``pass_fds``)."""

    _sb_session = False

    def __init__(self, *args, sb_session: bool = False, **kwargs):
        self._sb_session = sb_session
        super().__init__(*args, **kwargs)

    def send_signal(self, sig):
        if self._sb_session:
            super().send_signal(sig)
        else:
            subprocess.Popen.send_signal(self, sig)

    def _execute_child(self, args, executable, preexec_fn, close_fds, pass_fds, cwd, env,
                       startupinfo, creationflags, shell, p2cread, p2cwrite, c2pread, c2pwrite,
                       errread, errwrite, restore_signals, gid, gids, uid, umask,
                       start_new_session, process_group):
        args = [args] if isinstance(args, (str, bytes, os.PathLike)) else list(args)
        program = _resolve(os.fsdecode(executable if executable is not None else args[0]), env)
        sys.audit("subprocess.Popen", program, args, cwd, env)
        self.pid = _spawn_tight(program, args, os.environ if env is None else env, restore_signals,
                                ((p2cread, 0), (c2pwrite, 1), (errwrite, 2)),
                                new_session=self._sb_session)
        self._child_created = True
        self._close_pipe_fds(p2cread, p2cwrite, c2pread, c2pwrite, errread, errwrite)


def run(cmd: list[str], *, input=None, capture_output=False, timeout=None, check=False,
        new_session: "bool | None" = None, **kwargs):
    """Drop-in ``subprocess.run`` that never forks on macOS (see the module
    docstring): the child started by ``_TightPopen`` (posix_spawn, its
    standard streams only), a bare program resolved on PATH
    (``FileNotFoundError`` without starting anything when it isn't there).
    Only list-form commands (no ``shell=True``); an option that needs a fork
    is refused (``ValueError``).

    With a ``timeout`` the child leads a session of its own and the
    timeout's kill (or an exception's) ends its whole process group — what
    it started too (GitHub #49: ``uade123 -g`` left ``uadecore`` running).
    ``new_session`` True / False (or ``start_new_session=False``) asks for
    that, or not, whatever the timeout.  The server's stop ends such a run
    still going (``kill_runs``)."""
    if kwargs.get("start_new_session") is False:        # (asked for none: as new_session=False)
        kwargs.pop("start_new_session")
        new_session = False
    if new_session is None:
        new_session = timeout is not None
    new_session = bool(new_session) and os.name == "posix"
    if sys.platform != "darwin":
        if not new_session or kwargs.get("process_group") not in (None, -1):
            return subprocess.run(cmd, input=input, capture_output=capture_output,
                                  timeout=timeout, check=check, **kwargs)
        kwargs["start_new_session"] = True
        _std_kwargs(input, capture_output, kwargs)
        return _run(_GroupPopen, cmd, input, timeout, check, kwargs)
    if kwargs.get("close_fds") is True:
        raise ValueError(
            "forksafe.run() with close_fds=True forces the fork path — "
            "omit it (the helper sets close_fds=False itself)")
    if kwargs.get("shell"):
        raise ValueError("forksafe.run() takes a list command, not shell=True")
    _std_kwargs(input, capture_output, kwargs)
    if _needs_fork({k: v for k, v in kwargs.items() if k not in ("stdin", "stdout", "stderr")}):
        raise ValueError("forksafe.run(): these options need a fork (a working folder, a session, "
                         "groups, preexec_fn, pass_fds …) — not allowed")
    kwargs["close_fds"] = False
    kwargs["sb_session"] = new_session
    return _run(_TightPopen, list(cmd), input, timeout, check, kwargs)


def _std_kwargs(input, capture_output, kwargs) -> None:
    """``input`` / ``capture_output`` as Popen's standard streams (as
    ``subprocess.run`` sets them)."""
    if input is not None:
        if kwargs.get("stdin") is not None:
            raise ValueError("stdin and input arguments may not both be used.")
        kwargs["stdin"] = subprocess.PIPE
    if capture_output:
        if kwargs.get("stdout") is not None or kwargs.get("stderr") is not None:
            raise ValueError("stdout and stderr arguments may not be used with capture_output.")
        kwargs["stdout"] = subprocess.PIPE
        kwargs["stderr"] = subprocess.PIPE


def _run(popen, cmd, input, timeout, check, kwargs):
    """``subprocess.run`` (3.12) with ``popen`` as its Popen class — whose
    ``kill`` ends the child's process group when it leads one."""
    process = popen(cmd, **kwargs)
    tracked = isinstance(process, _GroupPopen) and (
        not isinstance(process, _TightPopen) or process._sb_session)
    if tracked:
        with _runs_lock:
            _RUNS.add(process)
    with process:                           # as subprocess.run (3.12) does
        try:
            stdout, stderr = process.communicate(input, timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            raise
        except BaseException:
            process.kill()
            raise
        finally:
            if tracked:
                with _runs_lock:
                    _RUNS.discard(process)
        retcode = process.poll()
        if check and retcode:
            raise subprocess.CalledProcessError(retcode, process.args, output=stdout, stderr=stderr)
    return subprocess.CompletedProcess(process.args, retcode, stdout, stderr)


# The ``run()`` children of this process that lead a session of their own
# and haven't ended: what ``kill_runs`` ends.
_RUNS: "set[subprocess.Popen]" = set()
_runs_lock = threading.Lock()


def kill_runs() -> int:
    """SIGKILL every ``run()`` still going in this process's threads that
    leads a session of its own, with its group — the server stops (such a
    child left the server's group: a Ctrl-C or a group kill doesn't reach
    it).  Returns how many."""
    with _runs_lock:
        procs = list(_RUNS)
    n = 0
    for pr in procs:
        try:
            pr.kill()
            n += 1
        except OSError:
            pass
    return n


def kill_tree(pid: int, *, group: bool = True) -> int:
    """SIGKILL process ``pid`` (verified to be the caller's, not reaped) and
    every process below it — each of those that leads a group of its own
    with that group (a ``run()`` child in a session of its own, and what it
    started).  ``group``: ``pid`` leads a group of its own, which is stopped
    first (nothing in it starts another process meanwhile) and then killed
    whole.  Returns how many processes below it were signalled.  A process
    below that ended between the listing and the kill (its pid maybe
    reused) is the one risk — the listing is milliseconds old."""
    if not isinstance(pid, int) or pid <= 0:
        return 0
    if group:
        try:
            os.killpg(pid, signal.SIGSTOP)
        except OSError:
            group = False
    n = 0
    try:
        from soniqboom.core import procinfo
        table = procinfo.process_table()
        kids: "dict[int, list[int]]" = {}
        for p_, (ppid, _st, _cmd) in table.items():
            kids.setdefault(ppid, []).append(p_)
        seen, stack = {pid}, [pid]
        while stack:
            for c in kids.get(stack.pop(), ()):
                if c in seen or str(table[c][1]).startswith("Z"):
                    continue
                seen.add(c)
                stack.append(c)
                try:
                    if os.getpgid(c) == c:
                        os.killpg(c, signal.SIGKILL)
                except OSError:
                    pass
                try:
                    os.kill(c, signal.SIGKILL)
                    n += 1
                except OSError:
                    pass
    finally:
        try:
            if group:
                os.killpg(pid, signal.SIGKILL)
            else:
                os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    return n


_ME: "str | None" = None


async def _crashed_before_exec(proc) -> bool:
    """Whether a forked child crashed before it ran its program — the fork
    child of a process that used Core Foundation / the network can crash in
    Network.framework's fork handler ("crashed on child side of fork
    pre-exec").  CPython returns from a fork start once the child exec'd or
    died (its close-on-exec error pipe closed).  A child whose command line
    is no longer this process's runs the program — answered at once, never
    waited for.  One that still has it, or whose command line can't be read
    (ended — a zombie or reaped — or, rarely, a live setuid program), is
    waited for up to ``_CRASH_WAIT_S``; its exit status tells whether it
    crashed."""
    global _ME
    pid = getattr(proc, "pid", None)
    if not isinstance(pid, int) or pid <= 0:
        return False
    from soniqboom.core import procinfo
    if not _ME:
        _ME = procinfo.cmdline(os.getpid()) or None
    now = procinfo.cmdline(pid)
    if now and now != _ME:
        return False
    try:
        rc = await asyncio.wait_for(proc.wait(), _CRASH_WAIT_S)
    except asyncio.TimeoutError:
        return False
    return rc in _CRASHED


def _on_uvloop() -> bool:
    try:
        return type(asyncio.get_running_loop()).__module__.startswith("uvloop")
    except RuntimeError:
        return False


# Every process ``spawn`` started that may still run: pid → (asyncio process,
# its event loop) — what the server's stop ends (``live_processes``).  Pruned
# at each start and read of the ended ones and of those whose loop is closed
# (its process can no longer be waited for there; its pid may be reused).
_LIVE: "dict[int, tuple]" = {}
_live_lock = threading.Lock()
# Set while the server stops: ``spawn`` refuses new processes
# (``SpawnsClosed``) — a render a stopping task still starts would outlive it.
_spawns_closed = False


class SpawnsClosed(RuntimeError):
    """``spawn`` was called while the server stops."""


def close_spawns() -> None:
    """The server stops: ``spawn`` refuses to start processes until
    ``open_spawns``."""
    global _spawns_closed
    _spawns_closed = True


def open_spawns() -> None:
    """A server run starts: ``spawn`` starts processes again."""
    global _spawns_closed
    _spawns_closed = False


def _prune_locked() -> None:
    for pid in [pid for pid, (pr, lp) in _LIVE.items()
                if getattr(pr, "returncode", None) is not None or lp.is_closed()]:
        _LIVE.pop(pid, None)
        _watchdog_note("-", pid)


def _register(proc, program=None) -> None:
    pid = getattr(proc, "pid", None)
    if not isinstance(pid, int) or pid <= 0:
        return
    loop = asyncio.get_running_loop()
    with _live_lock:
        _prune_locked()
        _LIVE[pid] = (proc, loop)
        if program is not None and getattr(proc, "returncode", None) is None:
            _watchdog_note("+", pid, os.path.basename(os.fsdecode(program)))


# ── Children end with the server ────────────────────────────────────────────
# A process ``spawn`` started must not outlive the server, also when the
# server dies without its stop (a crash, ``kill -9``): a renderer told to play
# on (zxtune ``--loop``) would go on writing its temp file for ever.
#
#   • Linux: the child asks the kernel for SIGKILL when its parent dies
#     (``prctl(PR_SET_PDEATHSIG)`` in a ``preexec_fn``; Linux forks anyway).
#   • elsewhere (macOS): one watchdog per server process — ``/usr/bin/awk``
#     reading a pipe whose only write end the server holds.  The server
#     writes ``+ <pid> <name>`` for each child it starts and ``- <pid>`` once
#     it has seen it end; the pipe reaches its end when the server's
#     descriptors close — it exited, however — and the watchdog then SIGKILLs
#     each child still listed whose parent is the server or init (it was
#     re-parented) and whose process name is the one recorded — with the
#     process group it leads (what it started) — never any other process.  An in-place restart (``os.execv``) closes the pipe too
#     (close-on-exec): the previous image's leftover children end with it.
#
# ``render_tmp.kill_orphan_renderers`` is the safety net at the next start.
_PR_SET_PDEATHSIG = 1
_prctl = None
_WATCHDOG_AWK = r"""
$1 == "+" { live[$2] = $3; next }
$1 == "-" { delete live[$2]; next }
END {
  for (p in live) {
    cmd = "ps -o ppid= -o ucomm= -p " p
    line = ""
    if ((cmd | getline line) > 0) {
      n = split(line, f, " ")
      if (n >= 2 && (f[1] == 1 || f[1] == srv) && f[2] == live[p]) system("kill -9 -" p " " p " 2>/dev/null")
    }
    close(cmd)
  }
}
"""
_AWK = "/usr/bin/awk"
_wd_lock = threading.Lock()
_wd = {"owner": None, "fd": -1, "pid": None}
# The process name ``ps -o ucomm`` shows: the program's file name, cut to
# MAXCOMLEN (16) characters.
_UCOMM_MAX = 16


def _pdeathsig_preexec():
    """A ``preexec_fn`` (Linux) that has the child SIGKILLed when the server
    dies — and ends it at once if the server died before it could ask.  None
    when the C library has no ``prctl``."""
    global _prctl
    if _prctl is None:
        try:
            import ctypes
            _prctl = ctypes.CDLL(None, use_errno=True).prctl
        except (OSError, AttributeError):
            _prctl = False
    if not _prctl:
        return None
    prctl, parent = _prctl, os.getpid()

    def _pre() -> None:
        prctl(_PR_SET_PDEATHSIG, int(signal.SIGKILL), 0, 0, 0)
        if os.getppid() != parent:
            os._exit(1)
    return _pre


def _watchdog_wanted() -> bool:
    return (sys.platform != "win32" and not sys.platform.startswith("linux")
            and os.environ.get("SONIQBOOM_CHILD_WATCHDOG", "1") != "0"
            and os.path.exists(_AWK))


def _watchdog_fd() -> int:
    """The write end of this process's watchdog pipe, the watchdog started
    on first use (``_wd_lock`` held); -1 when it can't be started."""
    me = os.getpid()
    if _wd["owner"] == me and _wd["fd"] >= 0:
        return _wd["fd"]
    if _wd["owner"] is not None and _wd["owner"] != me:
        _wd.update(owner=None, fd=-1, pid=None)     # a forked child: never its parent's
    r = w = nul = -1
    try:
        r, w = os.pipe()                            # both close-on-exec
        nul = os.open(os.devnull, os.O_RDWR)
        args = [_AWK, "-v", f"srv={me}", _WATCHDOG_AWK]
        if sys.platform == "darwin":
            pid = _spawn_tight(_AWK, args, dict(os.environ), True, ((r, 0), (nul, 1), (nul, 2)))
        else:
            pid = subprocess.Popen(args, stdin=r, stdout=nul, stderr=nul, close_fds=True).pid
        os.set_blocking(w, False)
    except Exception:                               # noqa: BLE001
        log.debug("child watchdog could not be started", exc_info=True)
        for fd in (w,):
            if fd >= 0:
                os.close(fd)
        w = -1
        pid = None
    finally:
        for fd in (r, nul):
            if fd >= 0:
                os.close(fd)
    _wd.update(owner=me, fd=w, pid=pid)
    return w


def _watchdog_note(op: str, pid: int, name: str = "") -> None:
    """Tell the watchdog that child ``pid`` started (``+``, its program's
    file name) or ended (``-``).  Never blocks: a record the pipe can't take
    now is dropped (the start's sweep is the safety net)."""
    if not _watchdog_wanted():
        return
    name = "".join(ch for ch in name if not ch.isspace())[:_UCOMM_MAX]
    if op == "+" and not name:
        return
    with _wd_lock:
        if op == "-" and _wd["owner"] != os.getpid():
            return                                  # nothing was recorded here
        fd = _watchdog_fd()
        if fd < 0:
            return
        line = (f"+ {pid} {name}\n" if op == "+" else f"- {pid}\n").encode()
        try:
            os.write(fd, line)
        except BlockingIOError:
            pass
        except OSError:                             # the watchdog ended: start another
            try:
                os.close(fd)
            except OSError:
                pass
            _wd.update(fd=-1)


def live_processes() -> list:
    """The processes ``spawn`` started on the running event loop that haven't
    ended (as far as it has seen)."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return []
    with _live_lock:
        _prune_locked()
        return [pr for pr, lp in _LIVE.values() if lp is loop]


async def spawn(program, *args, **kwargs):
    """``_spawn`` (below), recorded until it ends (``live_processes``) —
    refused with ``SpawnsClosed`` while the server stops.  The process ends
    with the server, however the server ends (see "Children end with the
    server" above).  It leads a session of its own, and its ``kill()`` /
    ``terminate()`` / ``send_signal()`` signal its whole process group (see
    "A child's own children die with it" in the module docstring) — but on
    the standard asyncio loop on macOS, where a session needs a fork, unless
    the caller asks for one (``start_new_session=True``)."""
    if _spawns_closed:
        raise SpawnsClosed(f"not starting {os.path.basename(os.fspath(program))}: "
                           "the server is stopping")
    if (os.name == "posix" and kwargs.get("start_new_session") is None
            and kwargs.get("process_group") in (None, -1)
            and (sys.platform != "darwin" or _on_uvloop())):
        kwargs["start_new_session"] = True
    if sys.platform.startswith("linux") and kwargs.get("preexec_fn") is None:
        pre = _pdeathsig_preexec()
        if pre is not None:
            kwargs["preexec_fn"] = pre
    out = kwargs.get("stdout")
    if isinstance(out, int) and out in _PIPE_WRITE_ENDS:
        _handing.fd = out                    # set last: nothing forks before the start's own fork
    try:
        proc = await _spawn(program, *args, **kwargs)
    finally:
        _handing.fd = None
    if kwargs.get("start_new_session") is True and isinstance(getattr(proc, "pid", None), int):
        _group_signals(proc)
    _register(proc, program)
    return proc


def _group_signals(proc) -> None:
    """``proc`` (an asyncio process leading a session of its own): its
    ``send_signal`` / ``terminate`` / ``kill`` signal its whole process
    group while it isn't reaped — else as before (``ProcessLookupError``
    once it has ended)."""
    def wrap(name, sig_of):
        own = getattr(proc, name, None)
        if own is None:
            return

        def signal_it(*a):
            if not _signal_group(proc.pid, getattr(proc, "returncode", 0), sig_of(*a)):
                own(*a)
        setattr(proc, name, signal_it)

    wrap("send_signal", lambda sig: sig)
    wrap("terminate", lambda: signal.SIGTERM)
    wrap("kill", lambda: signal.SIGKILL)
    proc._sb_group = True


async def _spawn(program, *args, **kwargs):
    """``asyncio.create_subprocess_exec`` that never forks on macOS (see the
    module docstring).  The process runs in the background and is handled —
    pipes, ``wait``, ``kill``, cancellation — exactly as
    ``asyncio.create_subprocess_exec``'s; the program keeps its own name as
    ``argv[0]``.

    uvloop (the server's loop): passed through — libuv starts it with
    posix_spawn and ``POSIX_SPAWN_CLOEXEC_DEFAULT``.  Only ``preexec_fn`` /
    ``pass_fds`` make uvloop fork; such a start is checked like a fork below.

    The standard asyncio loop: ``close_fds=False``, descriptors swept to
    close-on-exec, the program resolved on PATH (passed as ``executable``;
    ``FileNotFoundError`` without starting anything when it isn't there) —
    CPython's posix_spawn path.  A start whose options still need a fork
    (``_needs_fork``: ``cwd``, ``start_new_session``, …) forks as before and
    is started again, up to ``FORK_RETRIES`` times, when its child ended by a
    crash signal before it ran the program (``_crashed_before_exec``; a
    program that crashes by itself within milliseconds of starting is
    indistinguishable and started that often too, then its crashed process
    is returned).  Cancelled during that check, the child is killed.

    Elsewhere than macOS: ``asyncio.create_subprocess_exec`` unchanged."""
    if sys.platform != "darwin":
        return await asyncio.create_subprocess_exec(program, *args, **kwargs)
    if kwargs.get("close_fds") is True:
        raise ValueError("forksafe.spawn() with close_fds=True forces a fork — omit it")
    if _on_uvloop():
        if kwargs.get("preexec_fn") is None and not kwargs.get("pass_fds"):
            return await asyncio.create_subprocess_exec(program, *args, **kwargs)
    elif not _needs_fork(kwargs):
        kwargs.setdefault("executable", _resolve(os.fspath(program), kwargs.get("env")))
        kwargs["close_fds"] = False
        _cloexec_all()
        return await asyncio.create_subprocess_exec(program, *args, **kwargs)
    for attempt in range(FORK_RETRIES + 1):
        proc = await asyncio.create_subprocess_exec(program, *args, **kwargs)
        if attempt == FORK_RETRIES:
            return proc
        try:
            crashed = await _crashed_before_exec(proc)
        except BaseException:
            try:
                proc.kill()
            except (ProcessLookupError, OSError):
                pass
            raise
        if not crashed:
            return proc
        log.warning("%s ended at once by signal %d after a fork (the fork's child can crash "
                    "before it runs the program) — starting it again (%d of %d)",
                    os.path.basename(os.fspath(program)), -proc.returncode, attempt + 1, FORK_RETRIES)
    return proc



# Write ends of ``spawn_pipe_stdout`` pipes not yet closed in this process.
# A Python ``os.fork`` in that window (the scanner's process pool on Linux)
# would hand the child a copy that is never exec'd away, and the reader would
# not see the end of the pipe until that child exits — the child closes them.
# Except the one ``spawn`` is handing to the child it starts right now
# (``_handing.fd``, this thread, cleared by that fork): a start with a
# ``preexec_fn`` (``spawn`` adds one on Linux) runs these hooks in the child
# before it makes that end its stdout.
_PIPE_WRITE_ENDS: set[int] = set()
_pipe_lock = threading.Lock()
_handing = threading.local()


def _pipe_lock_acquire() -> None:
    _pipe_lock.acquire()


def _pipe_lock_release() -> None:
    _handing.fd = None                       # handed to the first fork only
    _pipe_lock.release()


def _close_pipe_write_ends_in_child() -> None:
    global _pipe_lock
    keep = getattr(_handing, "fd", None)
    for fd in _PIPE_WRITE_ENDS:
        if fd == keep:
            continue
        try:
            os.close(fd)
        except OSError:
            pass
    _PIPE_WRITE_ENDS.clear()
    _handing.fd = None
    _pipe_lock = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(before=_pipe_lock_acquire, after_in_parent=_pipe_lock_release,
                        after_in_child=_close_pipe_write_ends_in_child)


class _BorrowedFd:
    """A pipe end handed to uvloop's ``connect_read_pipe``, which closes the
    descriptor itself (libuv owns it once opened, also when the connect
    fails or is cancelled): ``close()`` must not close it a second time."""

    def __init__(self, fd: int):
        self._fd = fd

    def fileno(self) -> int:
        return self._fd

    def close(self) -> None:
        pass


async def spawn_pipe_stdout(program, *args, limit: int = 2 ** 16, **kwargs):
    """``spawn()`` whose ``proc.stdout`` reads from a real pipe (``os.pipe``).

    uvloop's ``stdout=PIPE`` is a Unix socketpair, and a program that opens
    ``/dev/stdout`` by name gets ``ENXIO`` on Linux, where that name reopens
    ``/proc/self/fd/1`` and a socket can't be reopened.  ``uade123 -c``
    does that through libao ("Can not open ao device: 6").  ``proc.stdout``
    is an ``asyncio.StreamReader`` (``limit`` is its buffer limit, also
    passed to ``spawn``); read it, ``wait()`` — not ``communicate()``,
    which needs the loop's own stdout pipe.  The caller must call
    ``close_stdout(proc)`` when done with the process, in every case: uvloop
    keeps the descriptor open after the end of the pipe, and a reader that
    stopped early never reaches it."""
    if "stdout" in kwargs:
        raise ValueError("spawn_pipe_stdout() makes the stdout pipe itself")
    with _pipe_lock:
        r, w = os.pipe()                     # both close-on-exec (PEP 446)
        _PIPE_WRITE_ENDS.add(w)
    try:
        proc = await spawn(program, *args, stdout=w, limit=limit, **kwargs)
    except BaseException:
        os.close(r)
        raise
    finally:
        with _pipe_lock:                     # the child holds its own copy
            _PIPE_WRITE_ENDS.discard(w)
            os.close(w)
    loop = asyncio.get_running_loop()
    pipe = None
    try:
        reader = asyncio.StreamReader(limit=limit, loop=loop)
        pipe = _BorrowedFd(r) if _on_uvloop() else os.fdopen(r, "rb", buffering=0)
        transport, _ = await loop.connect_read_pipe(
            lambda: asyncio.StreamReaderProtocol(reader, loop=loop), pipe)
    except BaseException:
        try:
            proc.kill()
        except (ProcessLookupError, OSError):
            pass
        if pipe is None:
            os.close(r)
        elif not isinstance(pipe, _BorrowedFd):
            pipe.close()                     # a no-op when the transport closed it
        raise
    proc.stdout = reader
    proc._sb_stdout_transport = transport
    return proc


def close_stdout(proc) -> None:
    """Close the stdout pipe ``spawn_pipe_stdout`` opened for ``proc`` (a
    no-op for any other process, and when called again)."""
    transport = getattr(proc, "_sb_stdout_transport", None)
    if transport is not None:
        proc._sb_stdout_transport = None
        transport.close()

#!/usr/bin/env python3
import gzip, json, os, shutil, sys, datetime, subprocess, re, time, threading, fcntl, hashlib, tarfile, signal, errno
import lic

VAR = "/var/packages/VmwareBackup/var"
TARGET = "/var/packages/VmwareBackup/target"
TASKS = os.path.join(VAR, "tasks.json")
LOG = os.path.join(VAR, "backup.log")
STATUS = os.path.join(VAR, "status.json")
_log_path = LOG
_job_id = ""
_pause_note = "На паузе"
_paused_total = 0.0
_control_off = False
_BOOK_SECRET = b"ip-ermakov.vmware-task-book.v1"
_SECRET = ("user", "pass")
_prepared = False
_VIM_TRY = ("", "8.0.3.0", "7.0.3.0", "6.7.0", "6.5.0", "6.0")


def task_log_path(task_id):
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", str(task_id or ""))
    if not safe:
        return LOG
    folder = os.path.join(VAR, "logs")
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, safe + ".log")


def use_log(task_id):
    global _log_path, _job_id, _paused_total, _pause_note, _control_off
    _job_id = str(task_id or "")
    _paused_total = 0.0
    _pause_note = "На паузе"
    _control_off = False
    _log_path = task_log_path(task_id)


def govc_bin():
    arch = os.uname().machine
    if arch in ("aarch64", "arm64"):
        name = "govc-linux-arm64"
    elif arch in ("x86_64", "amd64"):
        name = "govc-linux-amd64"
    else:
        return ""
    path = os.path.join(TARGET, "bin", name)
    return path if os.path.isfile(path) else ""


def _safe_id(task_id):
    return re.sub(r"[^A-Za-z0-9_-]", "_", str(task_id or "")) or "x"


def pid_path(task_id):
    return os.path.join(VAR, "run", _safe_id(task_id) + ".pid")


def _pid_alive(pid):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError as exc:
        if getattr(exc, "errno", None) == errno.EPERM:
            return True
        return False
    return True


def mark_running(task_id):
    folder = os.path.join(VAR, "run")
    os.makedirs(folder, exist_ok=True)
    path = pid_path(task_id)
    payload = ("%s\n%s\n" % (os.getpid(), task_id)).encode("utf-8")
    for _ in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            try:
                pid = int(open(path, encoding="utf-8").read().splitlines()[0] or "0")
            except Exception:
                pid = 0
            if _pid_alive(pid) and pid != os.getpid():
                return False
            try:
                os.remove(path)
            except OSError:
                return False
            continue
        else:
            try:
                os.write(fd, payload)
            finally:
                os.close(fd)
            return True
    return False


def clear_running(task_id):
    path = pid_path(task_id)
    try:
        pid = int(open(path, encoding="utf-8").read().splitlines()[0] or "0")
    except Exception:
        return
    if pid != os.getpid():
        return
    try:
        os.remove(path)
    except OSError:
        pass


def _pid_missing(pid):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return True
    if pid <= 0:
        return True
    try:
        os.kill(pid, 0)
    except OSError as exc:
        return getattr(exc, "errno", None) != errno.EPERM
    return False


def alive_ids():
    folder = os.path.join(VAR, "run")
    found = []
    seen = set()
    if os.path.isdir(folder):
        for name in os.listdir(folder):
            if not name.endswith(".pid"):
                continue
            path = os.path.join(folder, name)
            try:
                lines = open(path, encoding="utf-8").read().splitlines()
                pid = int(lines[0] or "0")
                real = lines[1] if len(lines) > 1 else name[:-4]
            except Exception:
                pid, real = 0, name[:-4]
            if _pid_missing(pid):
                try:
                    os.remove(path)
                except OSError:
                    pass
                continue
            args = _proc_cmdline_args(pid)
            if args and not _is_our_backup(args):
                try:
                    os.remove(path)
                except OSError:
                    pass
                continue
            found.append(str(real))
            seen.add(str(real))
    for task_id, pid in _scan_workers():
        if task_id in seen:
            continue
        _adopt(task_id, pid)
        found.append(task_id)
        seen.add(task_id)
    return found


def notify(text):
    title = "Synology VMware Backup & Restore"
    binary = "/usr/syno/bin/synodsmnotify"
    if not os.path.isfile(binary):
        return
    try:
        subprocess.run([binary, "@administrators", title, text], timeout=20,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def set_status(**kw):
    task_id = str(kw.get("task_id") or "")
    if kw.get("phase") != "pause" and task_id and control_get(task_id) == "pause":
        return
    data = {
        "running": bool(kw.get("running")),
        "task_id": task_id,
        "db": kw.get("db") or "",
        "percent": int(kw.get("percent") or 0),
        "phase": kw.get("phase") or "",
        "message": kw.get("message") or "",
        "updated": time.time(),
    }
    try:
        folder = os.path.join(VAR, "state")
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, _safe_id(task_id) + ".json")
        tmp = "%s.%s.tmp" % (path, os.getpid())
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        pass


class JobStopped(Exception):
    pass


def control_path(task_id):
    return os.path.join(VAR, "run", _safe_id(task_id) + ".ctrl")


def clear_control(task_id):
    try:
        os.remove(control_path(task_id))
    except OSError:
        pass


def ignore_control():
    global _control_off
    _control_off = True


def control_get(task_id):
    try:
        text = open(control_path(task_id), encoding="utf-8").read().strip().lower()
    except OSError:
        return ""
    if text in ("pause", "cancel"):
        return text
    return ""


def request_control(task_id, action):
    action = (action or "").strip().lower()
    os.makedirs(os.path.join(VAR, "run"), exist_ok=True)
    path = control_path(task_id)
    if action == "resume":
        clear_control(task_id)
        return True
    if action not in ("pause", "cancel"):
        return False
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(action + "\n")
    os.replace(tmp, path)
    return True

_PKG_TOKEN = "VmwareBackup"
_COPY_SUFFIXES = (".ova", ".ova.gz", ".partial")


def _proc_cmdline_args(pid):
    try:
        raw = open("/proc/%d/cmdline" % int(pid), "rb").read()
    except (OSError, ValueError):
        return None
    if not raw:
        return []
    return [part.decode("utf-8", "replace") for part in raw.split(b"\x00") if part]


def _is_our_backup(args):
    if not args:
        return False
    mine = os.path.abspath(__file__)
    script = False
    for arg in args:
        text = str(arg).replace("\\", "/")
        if os.path.abspath(text) == mine:
            return True
        if os.path.basename(text) in ("backup.py", "backup.sh"):
            script = True
    if not script:
        return False
    return _PKG_TOKEN in " ".join(str(arg) for arg in args)


def _task_from_args(args):
    if not args:
        return ""
    for index, arg in enumerate(args):
        base = os.path.basename(str(arg).replace("\\", "/"))
        if base in ("backup.py", "backup.sh") and index + 1 < len(args):
            nxt = str(args[index + 1])
            if nxt.startswith("-"):
                continue
            if re.match(r"^[A-Za-z0-9_-]{1,80}$", nxt):
                return nxt
        if arg == "--restore" and index + 1 < len(args):
            path = args[index + 1]
            try:
                with open(path, encoding="utf-8") as handle:
                    data = json.load(handle)
            except Exception:
                continue
            if isinstance(data, dict):
                tid = str(data.get("task_id") or data.get("id") or "")
                if re.match(r"^[A-Za-z0-9_-]{1,80}$", tid):
                    return tid
    return ""


def _scan_workers():
    found = []
    try:
        names = os.listdir("/proc")
    except OSError:
        return found
    for name in names:
        if not name.isdigit():
            continue
        args = _proc_cmdline_args(name)
        if not args or not _is_our_backup(args):
            continue
        task_id = _task_from_args(args)
        if not task_id:
            continue
        found.append((task_id, int(name)))
    return found


def _adopt(task_id, pid):
    try:
        os.makedirs(os.path.join(VAR, "run"), exist_ok=True)
        path = pid_path(task_id)
        tmp = path + ".adopt"
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write("%s\n%s\n" % (int(pid), task_id))
        os.replace(tmp, path)
    except OSError:
        pass


def find_worker(task_id):
    task_id = str(task_id or "")
    if not task_id:
        return 0
    path = pid_path(task_id)
    try:
        pid = int(open(path, encoding="utf-8").read().splitlines()[0] or "0")
    except Exception:
        pid = 0
    if pid and _pid_alive(pid):
        args = _proc_cmdline_args(pid)
        if args and _is_our_backup(args) and _task_from_args(args) == task_id:
            return pid
    for found_id, found_pid in _scan_workers():
        if found_id == task_id:
            _adopt(task_id, found_pid)
            return found_pid
    return 0


def _boot_time():
    try:
        handle = open("/proc/stat", encoding="utf-8")
    except OSError:
        return 0
    try:
        for line in handle:
            if line.startswith("btime "):
                try:
                    return int(line.split()[1])
                except (IndexError, ValueError):
                    return 0
    finally:
        handle.close()
    return 0


def _proc_started(pid):
    try:
        text = open("/proc/%d/stat" % int(pid), encoding="utf-8").read()
    except (OSError, ValueError):
        return 0.0
    cut = text.rfind(")")
    if cut < 0:
        return 0.0
    fields = text[cut + 2:].split()
    try:
        ticks = int(fields[19])
    except (IndexError, ValueError):
        return 0.0
    try:
        hz = os.sysconf("SC_CLK_TCK")
    except (ValueError, OSError, AttributeError):
        hz = 100
    btime = _boot_time()
    if not btime or not hz:
        return 0.0
    return float(btime) + (float(ticks) / float(hz))


def _code_mtime():
    try:
        return os.path.getmtime(os.path.abspath(__file__))
    except OSError:
        return 0.0


def _installed_mark():
    # Сборщик пакета ставит файлам старую дату, поэтому по mtime нельзя понять,
    # успела ли выгрузка загрузиться уже с этим кодом. Ориентир — старт службы.
    # Тест подменяет _code_mtime, и тогда берётся его значение.
    try:
        file_m = os.path.getmtime(os.path.abspath(__file__))
    except OSError:
        file_m = 0.0
    try:
        mark = float(_code_mtime() or 0)
    except Exception:
        mark = 0.0
    if mark and file_m and abs(mark - file_m) > 5:
        return mark
    started = _proc_started(os.getpid())
    parent = _proc_started(os.getppid()) if os.getppid() > 1 else 0.0
    picks = []
    if started > 0:
        picks.append(started)
    if parent > 0 and started > 0 and 0 <= (started - parent) < 86400:
        picks.append(parent)
    if picks:
        return min(picks)
    return mark or file_m or 0.0


def _worker_live(pid):
    # Процесс, запущенный уже этой службой, сам читает команду паузы.
    # Более ранний процесс файл команды не увидит: его нужно остановить снаружи.
    started = _proc_started(pid)
    mark = _installed_mark()
    if started <= 0 or mark <= 0:
        return False
    return started + 2.0 >= mark


def _stat_fields(pid):
    try:
        text = open("/proc/%d/stat" % int(pid), encoding="utf-8").read()
    except (OSError, ValueError):
        return []
    cut = text.rfind(")")
    if cut < 0:
        return []
    return text[cut + 2:].split()


def _children_of(pid):
    kids = []
    try:
        parent = int(pid)
    except (TypeError, ValueError):
        return kids
    try:
        names = os.listdir("/proc")
    except OSError:
        return kids
    for name in names:
        if not name.isdigit():
            continue
        fields = _stat_fields(name)
        try:
            ppid = int(fields[1])
        except (IndexError, ValueError):
            continue
        if ppid == parent:
            kids.append(int(name))
    return kids


def _tree(pid):
    if not pid:
        return []
    order = [int(pid)]
    seen = set(order)
    index = 0
    while index < len(order):
        for kid in _children_of(order[index]):
            if kid not in seen and kid > 1:
                seen.add(kid)
                order.append(kid)
        index += 1
    return order


def _kill_pid(pid, sig):
    try:
        os.kill(int(pid), sig)
        return True
    except OSError:
        return False


def held_path(task_id):
    return os.path.join(VAR, "run", _safe_id(task_id) + ".held")


def _held_load(task_id):
    try:
        with open(held_path(task_id), encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _held_save(task_id, pids, state, phase):
    os.makedirs(os.path.join(VAR, "run"), exist_ok=True)
    payload = {
        "pids": [int(item) for item in pids],
        "phase": phase if phase != "pause" else "",
        "message": (state or {}).get("message") or "",
        "percent": int((state or {}).get("percent") or 0),
        "db": (state or {}).get("db") or "",
    }
    path = held_path(task_id)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False)
    os.replace(tmp, path)


def _held_clear(task_id):
    try:
        os.remove(held_path(task_id))
    except OSError:
        pass


def _append_log(task_id, msg):
    line = "%s %s" % (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        path = task_log_path(task_id)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except Exception:
        pass


def _state_of_disk(task_id):
    path = os.path.join(VAR, "state", _safe_id(task_id) + ".json")
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _state_fresh(task_id, limit=180):
    data = _state_of_disk(task_id)
    if not data:
        return False, {}
    phase = data.get("phase") or ""
    if phase in ("done", "error", "cancel"):
        return False, data
    try:
        updated = float(data.get("updated") or 0)
    except (TypeError, ValueError):
        updated = 0
    if not updated or (time.time() - updated) > limit:
        return False, data
    return True, data


def _load_task(task_id):
    try:
        with open(TASKS, encoding="utf-8") as handle:
            tasks = json.load(handle)
    except Exception:
        return {}
    if not isinstance(tasks, list):
        return {}
    for task in tasks:
        if str(task.get("id") or "") != str(task_id):
            continue
        try:
            return open_task(task)
        except Exception:
            return dict(task)
    return {}


def _fd_writable(pid, name):
    try:
        text = open("/proc/%d/fdinfo/%s" % (int(pid), name), encoding="utf-8", errors="replace").read()
    except OSError:
        return False
    for line in text.splitlines():
        if not line.startswith("flags:"):
            continue
        parts = line.split()
        if len(parts) < 2:
            return False
        try:
            flags = int(parts[1], 8)
        except ValueError:
            return False
        return (flags & 3) != 0
    return False


def _open_copies(pids):
    found = []
    for pid in pids:
        folder = "/proc/%d/fd" % int(pid)
        try:
            names = os.listdir(folder)
        except OSError:
            continue
        for name in names:
            if not str(name).isdigit():
                continue
            try:
                link = os.readlink(os.path.join(folder, name))
            except OSError:
                continue
            if not link.startswith("/volume"):
                continue
            low = link.lower()
            if not low.endswith(_COPY_SUFFIXES):
                continue
            if not _fd_writable(pid, name):
                continue
            if os.path.isfile(link) and link not in found:
                found.append(link)
    return found


def _read_task_log(task_id):
    try:
        return open(task_log_path(task_id), encoding="utf-8", errors="replace").read()
    except OSError:
        return ""


def _pending_snapshot(task_id):
    snap = ""
    for line in _read_task_log(task_id).splitlines():
        found = re.search(r"Снимок (syno-\d{8}-\d{6}) машины", line)
        if found:
            snap = found.group(1)
        if "Снимок удалён" in line:
            snap = ""
    return snap


def _pause_text(task_id):
    if _pending_snapshot(task_id):
        return "На паузе. Снимок машины остаётся до продолжения или отмены."
    return "На паузе"


def _legacy_cleanup(task_id, pids, copies):
    for path in copies or []:
        try:
            if os.path.isfile(path):
                os.remove(path)
                _append_log(task_id, "Удалена незаконченная копия: %s" % os.path.basename(path))
        except OSError as exc:
            _append_log(task_id, "Не удалось удалить %s: %s" % (os.path.basename(path), exc))
    task = _load_task(task_id)
    nas = os.path.realpath(task.get("nas_dir") or "") if task.get("nas_dir") else ""
    if nas.startswith("/volume") and os.path.isdir(nas):
        try:
            names = os.listdir(nas)
        except OSError:
            names = []
        for pid in pids or []:
            prefix = ".vmware-work-%s-" % int(pid)
            for name in names:
                if name.startswith(prefix):
                    remove_tree(os.path.join(nas, name))
        partial = ""
        for line in _read_task_log(task_id).splitlines():
            found = re.search(r"Архивация в (\S+\.ova\.gz)", line)
            if found:
                partial = found.group(1) + ".partial"
        if partial:
            remove_file(os.path.join(nas, partial))
    snap = _pending_snapshot(task_id)
    vm = task.get("vm") or ""
    if not snap or not vm or not task.get("host"):
        return
    try:
        gov = Govc(task.get("host"), task.get("port") or "443", task.get("user") or "", task.get("pass") or "")
        _append_log(task_id, "Удаление снимка %s" % snap)
        rc, out = gov.run(["snapshot.remove", "-vm.ipath", vm, snap], timeout=7200, quiet=True)
        if rc != 0:
            _append_log(task_id, "Снимок не удалён: %s. Удалите его в vSphere, иначе диск машины будет расти." % ((out or "")[-300:]))
        else:
            _append_log(task_id, "Снимок удалён")
    except Exception as exc:
        _append_log(task_id, "Снимок не удалён: %s. Удалите его в vSphere, иначе диск машины будет расти." % exc)


def _legacy_pause(task_id, pid, state):
    if not pid:
        return False, "Выгрузка ещё идёт, но её процесс сейчас не виден. Повторите через несколько секунд."
    pids = _tree(pid)
    phase = (state or {}).get("phase") or ""
    if phase == "pause":
        phase = ""
    try:
        _held_save(task_id, pids, state, phase)
    except OSError:
        pass
    stopped = 0
    for item in pids:
        if _kill_pid(item, signal.SIGSTOP):
            stopped += 1
    if not stopped:
        return False, "Не удалось поставить выгрузку на паузу."
    set_status(
        running=True,
        task_id=task_id,
        db=(state or {}).get("db") or "",
        percent=int((state or {}).get("percent") or 0),
        phase="pause",
        message=_pause_text(task_id),
    )
    _append_log(task_id, "Пауза")
    return True, ""


def _legacy_resume(task_id, pid, state):
    held = _held_load(task_id)
    pids = []
    for item in held.get("pids") or []:
        try:
            pids.append(int(item))
        except (TypeError, ValueError):
            continue
    if pid:
        for item in _tree(pid):
            if item not in pids:
                pids.append(item)
    for item in pids:
        _kill_pid(item, signal.SIGCONT)
    clear_control(task_id)
    _held_clear(task_id)
    phase = held.get("phase") or ""
    if phase == "pause":
        phase = ""
    message = held.get("message") or "Продолжение"
    set_status(
        running=True,
        task_id=task_id,
        db=held.get("db") or (state or {}).get("db") or "",
        percent=int(held.get("percent") or (state or {}).get("percent") or 0),
        phase=phase,
        message=message,
    )
    _append_log(task_id, "Продолжение")
    return True, ""


def _legacy_cancel(task_id, pid, state):
    pids = _tree(pid) if pid else []
    held = _held_load(task_id)
    for item in held.get("pids") or []:
        try:
            item = int(item)
        except (TypeError, ValueError):
            continue
        if item not in pids:
            pids.append(item)
    if not pids:
        return False, "Выгрузка ещё идёт, но её процесс сейчас не виден. Повторите через несколько секунд."
    copies = _open_copies(pids)
    for item in pids:
        _kill_pid(item, signal.SIGCONT)
    for item in reversed(pids):
        _kill_pid(item, signal.SIGTERM)
    time.sleep(0.2)
    for item in reversed(pids):
        _kill_pid(item, signal.SIGKILL)
    clear_control(task_id)
    try:
        _legacy_cleanup(task_id, pids, copies)
    except Exception as exc:
        _append_log(task_id, "Очистка после отмены: %s" % exc)
    _held_clear(task_id)
    try:
        os.remove(pid_path(task_id))
    except OSError:
        pass
    update_task_result(task_id, "cancel", "Отменено")
    set_status(
        running=False,
        task_id=task_id,
        db=(state or {}).get("db") or "",
        percent=0,
        phase="cancel",
        message="Отменено",
    )
    _append_log(task_id, "Копирование отменено")
    return True, ""


def apply_control(task_id, action):
    action = (action or "").strip().lower()
    task_id = str(task_id or "")
    if action not in ("pause", "resume", "cancel"):
        return False, "Неизвестная команда"
    if not task_id:
        return False, "Задание сейчас не выполняется."
    pid = find_worker(task_id)
    fresh, state = _state_fresh(task_id)
    held = _held_load(task_id)
    if not state:
        state = {}
    if action == "resume" and (pid or held):
        if pid and _worker_live(pid) and not held:
            request_control(task_id, "resume")
            return True, ""
        return _legacy_resume(task_id, pid, state)
    if not pid and not fresh:
        return False, "Задание сейчас не выполняется."
    if not pid:
        return False, "Выгрузка ещё идёт, но её процесс сейчас не виден. Повторите через несколько секунд."
    if _worker_live(pid) and not held:
        request_control(task_id, action)
        return True, ""
    if action == "pause":
        return _legacy_pause(task_id, pid, state)
    return _legacy_cancel(task_id, pid, state)


def signal_tree(proc, sig):
    if proc is None:
        return
    try:
        if proc.poll() is not None:
            return
    except Exception:
        return
    try:
        os.killpg(proc.pid, sig)
    except OSError:
        try:
            os.kill(proc.pid, sig)
        except OSError:
            pass


def note_pause(task_id):
    path = os.path.join(VAR, "state", _safe_id(task_id) + ".json")
    data = {}
    try:
        with open(path, encoding="utf-8") as handle:
            loaded = json.load(handle)
        if isinstance(loaded, dict):
            data = loaded
    except Exception:
        data = {}
    set_status(
        running=True,
        task_id=task_id,
        db=data.get("db") or "",
        percent=int(data.get("percent") or 0),
        phase="pause",
        message=_pause_note or "На паузе",
    )


def gate(task_id, proc=None):
    global _paused_total
    if _control_off:
        return 0.0
    task_id = str(task_id or "")
    if not task_id:
        return 0.0
    if control_get(task_id) not in ("pause", "cancel"):
        return 0.0
    held = 0.0
    stopped = False
    told = False
    while True:
        action = control_get(task_id)
        if action == "cancel":
            if stopped:
                signal_tree(proc, signal.SIGCONT)
            signal_tree(proc, signal.SIGTERM)
            time.sleep(0.2)
            signal_tree(proc, signal.SIGKILL)
            raise JobStopped("Копирование отменено")
        if action != "pause":
            if stopped:
                signal_tree(proc, signal.SIGCONT)
                log("Продолжение")
            return held
        if not told:
            told = True
            log("Пауза")
            try:
                note_pause(task_id)
            except Exception:
                pass
        if proc is not None and not stopped:
            try:
                alive = proc.poll() is None
            except Exception:
                alive = False
            if alive:
                signal_tree(proc, signal.SIGSTOP)
                stopped = True
        time.sleep(0.5)
        held += 0.5
        _paused_total += 0.5


def log(msg):
    line = "%s %s" % (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line, flush=True)
    try:
        os.makedirs(os.path.dirname(_log_path), exist_ok=True)
        with open(_log_path, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except Exception:
        pass


def update_task_result(task_id, status, message=""):
    if not task_id:
        return
    lock = None
    try:
        os.makedirs(VAR, exist_ok=True)
        lock = open(TASKS + ".lock", "a")
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            with open(TASKS, encoding="utf-8") as handle:
                tasks = json.load(handle)
        except Exception:
            return
        if not isinstance(tasks, list):
            return
        found = False
        for task in tasks:
            if str(task.get("id")) != str(task_id):
                continue
            task["last_status"] = status
            task["last_run"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            task["last_message"] = (message or "")[:300]
            found = True
            break
        if not found:
            return
        tmp = "%s.%s.tmp" % (TASKS, os.getpid())
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(tasks, handle, ensure_ascii=False, indent=2)
        os.replace(tmp, TASKS)
    except Exception:
        return
    finally:
        if lock is not None:
            try:
                fcntl.flock(lock, fcntl.LOCK_UN)
            except Exception:
                pass
            lock.close()


def valid_host(host):
    return bool(re.match(r"^[A-Za-z0-9._:-]{1,253}$", host or ""))


def valid_port(port):
    try:
        number = int(str(port or "443").strip())
    except ValueError:
        return False
    return 1 <= number <= 65535


def valid_vm(path):
    if not path or "\n" in path or "\r" in path or not str(path).startswith("/"):
        return False
    return ".." not in str(path).split("/")


def valid_label(text, limit=200):
    text = str(text or "")
    if not text or text.startswith("-") or "\n" in text or "\r" in text:
        return False
    return len(text) <= limit


def govc_lines(text):
    # govc переписывает строку прогресса через \r и вставляет \x1b[K.
    # В журнал попадает читаемый итог, без служебных символов.
    text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text or "")
    plain = []
    progress = []
    for piece in text.replace("\r", "\n").split("\n"):
        piece = piece.strip()
        if not piece:
            continue
        if "Downloading" in piece:
            progress.append(piece)
        else:
            plain.append(piece)
    if progress:
        plain.append(progress[-1])
    return plain


def _has_ovf(folder):
    try:
        names = os.listdir(folder)
    except OSError:
        return False
    for name in names:
        if name.lower().endswith(".ovf") and os.path.isfile(os.path.join(folder, name)):
            return True
    return False


def ovf_folder(folder):
    # govc export.ovf кладёт файлы в DIR/<имя>/, а не прямо в DIR.
    if _has_ovf(folder):
        return folder
    nested = []
    try:
        children = os.listdir(folder)
    except OSError:
        return folder
    for name in children:
        path = os.path.join(folder, name)
        if os.path.isdir(path) and _has_ovf(path):
            nested.append(path)
    if len(nested) == 1:
        return nested[0]
    return folder


def _list_tree(folder, limit=40):
    rows = []
    if not os.path.isdir(folder):
        return rows
    for root, _dirs, files in os.walk(folder):
        rel = os.path.relpath(root, folder)
        for name in sorted(files):
            item = name if rel == "." else rel.replace("\\", "/") + "/" + name
            rows.append(item)
            if len(rows) >= limit:
                return rows
    return rows


def safe_vm(name):
    cleaned = re.sub(r"[\x00-\x1f\\/:*?\"<>|]+", "_", str(name or "vm")).strip(" .")
    return cleaned[:80] or "vm"


def human_bytes(size):
    size = float(size or 0)
    if size >= 1073741824:
        return "%.1f ГБ" % (size / 1073741824)
    if size >= 1048576:
        return "%d МБ" % (size / 1048576)
    if size >= 1024:
        return "%d КБ" % (size / 1024)
    return "%d Б" % size


def clock_of(elapsed):
    elapsed = int(elapsed or 0)
    if elapsed < 60:
        return "%d с" % elapsed
    return "%d мин" % (elapsed // 60)


def free_bytes(path):
    try:
        st = os.statvfs(path)
    except OSError:
        return 0
    return int(st.f_bavail * st.f_frsize)


def dir_size(path):
    total = 0
    if not os.path.isdir(path):
        return 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return total


def remove_file(path):
    if not path:
        return
    try:
        if os.path.isfile(path):
            os.remove(path)
    except OSError as exc:
        log("Не удалось удалить %s: %s" % (path, exc))


def remove_tree(path):
    if not path or not os.path.isdir(path):
        return
    if not os.path.basename(path).startswith(".vmware-work-"):
        return
    shutil.rmtree(path, ignore_errors=True)


def _kill(proc):
    if proc is None or proc.poll() is not None:
        return
    signal_tree(proc, signal.SIGCONT)
    try:
        os.killpg(proc.pid, 15)
    except OSError:
        try:
            proc.kill()
        except OSError:
            return
    try:
        proc.wait(timeout=5)
    except Exception:
        try:
            os.killpg(proc.pid, 9)
        except OSError:
            pass


def extract_json(text):
    raw = text or ""
    start = raw.find("{")
    end = raw.rfind("}")
    if start < 0 or end <= start:
        start = raw.find("[")
        end = raw.rfind("]")
    if start < 0 or end <= start:
        return None
    try:
        return json.loads(raw[start:end + 1])
    except Exception:
        return None


def _low(obj):
    if not isinstance(obj, dict):
        return {}
    return {str(key).lower(): value for key, value in obj.items()}


def find_about(obj):
    if isinstance(obj, dict):
        low = _low(obj)
        if "version" in low and ("apitype" in low or "fullname" in low or "productlineid" in low):
            return low
        for value in obj.values():
            found = find_about(value)
            if found:
                return found
    elif isinstance(obj, list):
        for value in obj:
            found = find_about(value)
            if found:
                return found
    return None


def version_ok(version):
    parts = []
    for piece in str(version or "").split("."):
        number = ""
        for char in piece:
            if char.isdigit():
                number += char
            else:
                break
        if number == "":
            break
        parts.append(int(number))
    return bool(parts) and parts[0] >= 6


def parse_about(text):
    node = find_about(extract_json(text))
    if not node:
        return None
    version = str(node.get("version") or "")
    full = str(node.get("fullname") or node.get("name") or "")
    api = str(node.get("apitype") or "")
    line = str(node.get("productlineid") or "")
    kind = "vcenter" if api.lower() == "virtualcenter" or line.lower() == "vpx" else "esxi"
    return {"version": version, "full": full or version, "kind": kind, "api": api}


def human_govc(text, secret=""):
    raw = text or ""
    if secret and len(secret) >= 2:
        raw = raw.replace(secret, "********")
    low = raw.lower()
    if "handshake failure" in low or "protocol version" in low or "tls: " in low:
        return "Сервер не принимает соединение TLS 1.2. На ESXi 6.0 включите TLS 1.2 либо используйте ESXi 6.5 и новее или vCenter."
    if "incorrect user name" in low or "cannot complete login" in low or "invalidlogin" in low or "login failed" in low or "authentication" in low:
        return "Пользователь или пароль не подошли."
    if "connection refused" in low or "no route to host" in low or "i/o timeout" in low or "context deadline exceeded" in low or "no such host" in low:
        return "Сервер не отвечает. Проверьте адрес, порт 443 и что с NAS открыт доступ к vCenter или ESXi."
    lines = [line.strip() for line in raw.splitlines() if line.strip() and not line.strip().startswith("{")]
    if not lines:
        return "Нет подключения к vCenter или ESXi."
    # govc 0.56 печатает полный список команд, если параметры стоят до имени команды.
    # Список заканчивается строкой vsan.info — это не ошибка хранилища vSAN.
    tail = [line.strip() for line in raw.splitlines() if line.strip()]
    if raw.lstrip().startswith("Usage:") or (len(tail) > 8 and tail[-1] == "vsan.info" and "vsan.change" in tail[-4:]):
        return "Служебная программа vSphere не приняла команду. Обновите пакет Synology VMware Backup."
    if lines[-1] in ("vsan.info", "vsan.change"):
        return "Служебная программа vSphere не приняла команду. Обновите пакет Synology VMware Backup."
    return lines[-1][:400]


def walk_dicts(obj):
    if isinstance(obj, dict):
        yield obj
        for value in obj.values():
            for item in walk_dicts(value):
                yield item
    elif isinstance(obj, list):
        for value in obj:
            for item in walk_dicts(value):
                yield item


def parse_vm_info(text, path):
    name = str(path or "").rstrip("/").split("/")[-1] or "vm"
    power = ""
    guest = ""
    occupied = 0
    data = extract_json(text)
    if data is None:
        return {"path": path, "name": name, "power": "", "guest": "", "bytes": 0}
    for node in walk_dicts(data):
        low = _low(node)
        if not power and low.get("powerstate"):
            power = str(low.get("powerstate") or "")
        if not guest and low.get("guestfullname"):
            guest = str(low.get("guestfullname") or "")
        if "name" in low and any(key in low for key in ("runtime", "config", "summary", "guestfullname")):
            name = str(low.get("name") or name)
        if not occupied and "committed" in low:
            try:
                occupied = int(low.get("committed") or 0)
            except (TypeError, ValueError):
                occupied = 0
    return {"path": path, "name": name, "power": power, "guest": guest, "bytes": occupied}


def parse_datastores(text):
    data = extract_json(text)
    rows = []
    seen = set()
    if data is None:
        return rows
    for node in walk_dicts(data):
        low = _low(node)
        datastore_name = str(low.get("name") or "")
        if not datastore_name or "freespace" not in low and "capacity" not in low:
            continue
        if datastore_name in seen:
            continue
        seen.add(datastore_name)
        try:
            free = int(low.get("freespace") or 0)
        except (TypeError, ValueError):
            free = 0
        try:
            capacity = int(low.get("capacity") or 0)
        except (TypeError, ValueError):
            capacity = 0
        rows.append({
            "name": datastore_name,
            "path": str(low.get("path") or ""),
            "free": free,
            "capacity": capacity,
        })
    return rows


class _Prog(object):
    def __init__(self, handle, callback):
        self.handle = handle
        self.callback = callback
        self.size = 0
        self.mark = 0
        self.gate_at = 0.0

    def write(self, data):
        self.handle.write(data)
        self.size += len(data)
        now = time.time()
        if now - self.gate_at >= 0.4:
            self.gate_at = now
            gate(_job_id)
        if self.callback and self.size - self.mark >= 64 * 1048576:
            self.mark = self.size
            self.callback(self.size)
        return len(data)

    def flush(self):
        self.handle.flush()


class Govc(object):
    def __init__(self, host, port, user, password):
        self.host = (host or "").strip()
        self.port = str(port or "443").strip() or "443"
        self.user = user or ""
        self.password = password or ""
        self.vim = ""
        self.info = None
        self.bin = govc_bin()

    def endpoint(self):
        return "https://%s:%s/sdk" % (self.host, self.port)

    def env(self):
        env = dict(os.environ)
        env["HOME"] = VAR
        env["USERPROFILE"] = VAR
        env["GOVC_URL"] = self.endpoint()
        env["GOVC_USERNAME"] = self.user
        env["GOVC_PASSWORD"] = self.password
        env["GOVC_INSECURE"] = "1"
        env["GOVC_PERSIST_SESSION"] = "0"
        if self.vim:
            env["GOVC_VIM_VERSION"] = self.vim
        else:
            env.pop("GOVC_VIM_VERSION", None)
        return env

    def command(self, argv):
        # У govc 0.56 команда обязана идти первой: govc <COMMAND> [OPTIONS].
        # Флаги до команды печатают справку по всем командам, и в интерфейсе
        # остаётся последняя строка этого списка — «vsan.info».
        argv = list(argv or [])
        if not argv:
            raise RuntimeError("Пустая команда vSphere")
        cmd = [self.bin, argv[0], "-k=true", "-persist-session=false", "-u", self.endpoint()]
        if self.vim:
            cmd.extend(["-vim-version", self.vim])
        cmd.extend(argv[1:])
        return cmd

    def _spawn(self, argv):
        if not self.bin:
            arch = os.uname().machine
            raise RuntimeError("Эта модель NAS (%s) не может подключаться к vCenter и ESXi. Нужен процессор x86_64 или ARM64." % arch)
        if not valid_host(self.host) or not valid_port(self.port):
            raise RuntimeError("Укажите адрес сервера и порт, обычно 443.")
        os.makedirs(VAR, exist_ok=True)
        return subprocess.Popen(
            self.command(argv),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            env=self.env(), cwd=VAR, start_new_session=True)

    def run(self, argv, timeout=120, quiet=False):
        proc = self._spawn(argv)
        chunks = []

        def reader():
            for line in proc.stdout:
                shown = line.replace(self.password, "********") if self.password else line
                parts = govc_lines(shown)
                for part in parts:
                    chunks.append(part)
                    if not quiet:
                        log(part[:500])

        thread = threading.Thread(target=reader, daemon=True)
        thread.start()
        started = time.time()
        deadline = started + timeout
        try:
            while True:
                held = gate(_job_id, proc)
                if held:
                    deadline += held
                rc = proc.poll()
                if rc is not None:
                    break
                if time.time() > deadline:
                    _kill(proc)
                    raise RuntimeError("превышено время ожидания, %d с" % timeout)
                time.sleep(1)
        finally:
            if proc.poll() is None:
                _kill(proc)
            thread.join(2)
        return proc.returncode if proc.returncode is not None else 1, "\n".join(chunks)

    def run_watched(self, argv, timeout, tick=None):
        proc = self._spawn(argv)
        chunks = []

        def reader():
            for line in proc.stdout:
                shown = line.replace(self.password, "********") if self.password else line
                parts = govc_lines(shown)
                for part in parts:
                    chunks.append(part)
                    log(part[:500])

        thread = threading.Thread(target=reader, daemon=True)
        thread.start()
        deadline = time.time() + timeout
        try:
            while True:
                held = gate(_job_id, proc)
                if held:
                    deadline += held
                rc = proc.poll()
                if tick:
                    try:
                        tick()
                    except Exception:
                        pass
                if rc is not None:
                    break
                if time.time() > deadline:
                    _kill(proc)
                    raise RuntimeError("превышено время ожидания, %d с" % timeout)
                time.sleep(2)
        finally:
            if proc.poll() is None:
                _kill(proc)
        thread.join(2)
        return proc.returncode, "\n".join(chunks)

    def connect(self):
        if self.info:
            return self.info
        last = ""
        for vim in _VIM_TRY:
            self.vim = vim
            try:
                rc, out = self.run(["about", "-json"], timeout=45, quiet=True)
            except Exception as exc:
                last = str(exc)
                if "превышено время" in last:
                    break
                continue
            info = parse_about(out) if rc == 0 else None
            if info and version_ok(info.get("version")):
                self.info = info
                return info
            if info and not version_ok(info.get("version")):
                raise RuntimeError("Нужен vCenter или ESXi 6.0 и новее. На сервере %s." % (info.get("full") or info.get("version")))
            last = out or last
            low = (last or "").lower()
            if any(mark in low for mark in (
                "connection refused", "no route", "no such host", "i/o timeout",
                "incorrect user name", "invalidlogin", "cannot complete login",
                "handshake failure", "protocol version",
            )):
                break
        self.vim = ""
        raise RuntimeError(human_govc(last, self.password))

    def inventory(self, kind):
        rc, out = self.run(["find", "/", "-type", kind], timeout=120, quiet=True)
        if rc != 0:
            raise RuntimeError(human_govc(out, self.password))
        return [line.strip() for line in out.splitlines() if line.strip().startswith("/")]

    def list_vms(self):
        info = self.connect()
        paths = self.inventory("m")
        if not paths:
            return {"product": info.get("full") or "", "kind": info.get("kind") or "", "version": info.get("version") or "", "vms": []}

        def one(path):
            try:
                rc, out = self.run(["vm.info", "-json", "-vm.ipath", path], timeout=40, quiet=True)
            except Exception:
                rc, out = 1, ""
            if rc != 0:
                return {"path": path, "name": path.rstrip("/").split("/")[-1], "power": "", "guest": "", "bytes": 0}
            return parse_vm_info(out, path)

        rows = []
        lock = threading.Lock()
        pending = list(paths)

        def worker():
            while True:
                with lock:
                    if not pending:
                        return
                    path = pending.pop()
                row = one(path)
                with lock:
                    rows.append(row)

        threads = []
        for _ in range(min(6, len(paths))):
            thread = threading.Thread(target=worker, daemon=True)
            thread.start()
            threads.append(thread)
        for thread in threads:
            thread.join()
        rows.sort(key=lambda item: ((item.get("name") or "").lower(), item.get("path") or ""))
        return {
            "product": info.get("full") or "",
            "kind": info.get("kind") or "",
            "version": info.get("version") or "",
            "vms": rows,
        }

    def _datastores(self):
        paths = []
        try:
            paths = self.inventory("s")
        except Exception:
            paths = []
        if not paths:
            try:
                rc, out = self.run(["datastore.info", "-json"], timeout=90, quiet=True)
            except Exception:
                return []
            return parse_datastores(out) if rc == 0 else []
        stores = []
        for path in paths:
            name = path.rstrip("/").split("/")[-1] or "datastore"
            row = {"name": name, "path": path, "free": 0, "capacity": 0}
            try:
                rc, out = self.run(["datastore.info", "-json", path], timeout=45, quiet=True)
            except Exception:
                rc, out = 1, ""
            # Свойство info у хранилища vSAN иногда роняет весь запрос govc.
            # Имя с инвентаря всё равно оставляем, чтобы мастер не останавливался.
            if rc == 0:
                parsed = parse_datastores(out)
                if parsed:
                    got = parsed[0]
                    if got.get("name"):
                        row["name"] = got["name"]
                    row["free"] = got.get("free") or 0
                    row["capacity"] = got.get("capacity") or 0
            stores.append(row)
        return stores

    def list_target(self):
        info = self.connect()
        stores = self._datastores()
        try:
            hosts = [{"name": path.rstrip("/").split("/")[-1], "path": path} for path in self.inventory("h")]
        except Exception:
            hosts = []
        nets = []
        seen = set()
        for kind in ("n", "g"):
            try:
                paths = self.inventory(kind)
            except Exception:
                paths = []
            for path in paths:
                name = path.rstrip("/").split("/")[-1]
                if not name or name in seen:
                    continue
                seen.add(name)
                nets.append({"name": name, "path": path})
        return {
            "product": info.get("full") or "",
            "kind": info.get("kind") or "",
            "version": info.get("version") or "",
            "datastores": stores,
            "hosts": hosts,
            "networks": nets,
        }


# Поле размера в ustar — 11 восьмеричных цифр, предел 8 ГБ минус 1 байт.
# Более крупный диск пишется двоичным размером, магия остаётся ustar: так читает govc.
_OVA_USTAR_LIMIT = 8 ** 11


def _ova_tarinfo(tar, path, arcname):
    info = tar.gettarinfo(path, arcname=arcname)
    info.uid = 0
    info.gid = 0
    info.uname = "root"
    info.gname = "root"
    try:
        info.mtime = int(info.mtime or 0)
    except (TypeError, ValueError):
        info.mtime = 0
    if info.mtime < 0:
        info.mtime = 0
    return info


def _ova_header(info, encoding, errors):
    raw = info.tobuf(tarfile.GNU_FORMAT, encoding, errors)
    if len(raw) != 512:
        return raw
    buf = bytearray(raw)
    buf[257:265] = tarfile.POSIX_MAGIC
    for index in range(148, 156):
        buf[index] = 32
    total = sum(buf)
    chk = ("%06o\0" % total).encode("ascii")
    buf[148:155] = chk
    return bytes(buf)


def _write_ova_member(tar, path, arcname):
    info = _ova_tarinfo(tar, path, arcname)
    if not info.isfile():
        raise RuntimeError("В выгрузке «%s» не обычный файл" % arcname)
    if info.size < _OVA_USTAR_LIMIT:
        with open(path, "rb") as handle:
            tar.addfile(info, handle)
        return
    log("«%s» — %s, от 8 ГБ. Размер в архиве OVA записан расширенным полем." % (arcname, human_bytes(info.size)))
    header = _ova_header(info, tar.encoding, tar.errors)
    tar.fileobj.write(header)
    tar.offset += len(header)
    remaining = info.size
    with open(path, "rb") as handle:
        while remaining > 0:
            gate(_job_id)
            chunk = handle.read(1024 * 1024 if remaining > 1024 * 1024 else remaining)
            if not chunk:
                break
            tar.fileobj.write(chunk)
            remaining -= len(chunk)
    if remaining:
        raise RuntimeError("Файл «%s» оборвался при чтении" % arcname)
    extra = (tarfile.BLOCKSIZE - (info.size % tarfile.BLOCKSIZE)) % tarfile.BLOCKSIZE
    if extra:
        tar.fileobj.write(b"\0" * extra)
    tar.offset += info.size + extra


def archive_ova(folder, dest, on_progress=None):
    source = ovf_folder(folder)
    names = []
    for name in os.listdir(source):
        if os.path.isfile(os.path.join(source, name)):
            names.append(name)
    ovf = [name for name in names if name.lower().endswith(".ovf")]
    mf = [name for name in names if name.lower().endswith(".mf")]
    rest = sorted(name for name in names if name not in ovf and name not in mf)
    if not ovf:
        found = _list_tree(folder)
        log("Описание OVF не найдено. В папке выгрузки: %s" % (", ".join(found) or "пусто"))
        raise RuntimeError("Выгрузка не создала описание OVF")
    if source != folder:
        log("Файлы машины взяты из %s" % os.path.basename(source))
    tmp = dest + ".partial"
    try:
        with open(tmp, "wb") as handle:
            prog = _Prog(handle, on_progress)
            with gzip.GzipFile(filename="", fileobj=prog, mode="wb", compresslevel=6, mtime=0) as packed:
                with tarfile.open(fileobj=packed, mode="w|", format=tarfile.USTAR_FORMAT) as tar:
                    for name in ovf + rest + mf:
                        try:
                            _write_ova_member(tar, os.path.join(source, name), name)
                        except (ValueError, tarfile.TarError) as exc:
                            raise RuntimeError("Файл «%s» не помещается в архив OVA: %s" % (name, exc))
            prog.flush()
        if not os.path.isfile(tmp) or os.path.getsize(tmp) < 32:
            raise RuntimeError("Архив получился пустым")
        os.replace(tmp, dest)
    except Exception:
        remove_file(tmp)
        raise


def unpack_archive(path, on_progress=None):
    if not str(path).lower().endswith(".gz"):
        return path, False
    folder = os.path.dirname(path) or VAR
    base = os.path.basename(path)
    if base.lower().endswith(".gz"):
        base = base[:-3]
    raw = os.path.join(folder, ".restore-%s-%s" % (os.getpid(), base))
    size = 0
    try:
        with gzip.open(path, "rb") as src, open(raw, "wb") as out:
            while True:
                gate(_job_id)
                chunk = src.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                size += len(chunk)
                if on_progress and size % (64 * 1048576) < 1048576:
                    on_progress(size)
        if on_progress:
            on_progress(size)
        log("Распаковано %s" % human_bytes(size))
        return raw, True
    except Exception:
        remove_file(raw)
        raise


def rotate(task, nas_dir, vm_name):
    if task.get("rot_on") is False or not os.path.isdir(nas_dir):
        return
    prefix = safe_vm(vm_name) + "_"
    files = []
    for name in os.listdir(nas_dir):
        path = os.path.join(nas_dir, name)
        low = name.lower()
        if name.startswith(prefix) and (low.endswith(".ova") or low.endswith(".ova.gz")) and os.path.isfile(path):
            files.append(path)
    files.sort(key=lambda item: os.path.getmtime(item), reverse=True)
    mode = task.get("rot_mode")
    if mode == "smart":
        chosen = smart_keep(files)
        limit = int(task.get("keep") or 256)
        if limit > 0:
            chosen = sorted(chosen, key=lambda item: os.path.getmtime(item), reverse=True)[:limit]
        keep = set(chosen)
    else:
        limit = int(task.get("keep") or 7)
        if limit <= 0:
            return
        keep = set(files[:limit])
    for path in files:
        if path not in keep:
            os.remove(path)
            log("Ротация: удалён %s" % os.path.basename(path))


def smart_keep(files):
    now = datetime.datetime.now()
    chosen = []
    seen_day = set()
    seen_week = set()
    for path in files:
        moment = datetime.datetime.fromtimestamp(os.path.getmtime(path))
        age = now - moment
        if age.total_seconds() <= 86400:
            chosen.append(path)
            continue
        if age.days <= 31:
            key = moment.strftime("%Y-%m-%d")
            if key not in seen_day:
                seen_day.add(key)
                chosen.append(path)
            continue
        year, week, _day = moment.isocalendar()
        key = (year, week)
        if key not in seen_week:
            seen_week.add(key)
            chosen.append(path)
    return chosen


def backup_vm(task):
    global _pause_note
    host = task.get("host") or ""
    port = str(task.get("port") or "443")
    user = task.get("user") or ""
    password = task.get("pass") or ""
    vm = task.get("vm") or ""
    vm_name = task.get("vm_name") or vm.rstrip("/").split("/")[-1] or "vm"
    nas = os.path.realpath(task.get("nas_dir") or "")
    task_id = task.get("id")
    if not valid_vm(vm):
        raise RuntimeError("В задании не указана виртуальная машина")
    if not nas.startswith("/volume"):
        raise RuntimeError("Папка на NAS должна быть на томе")
    os.makedirs(nas, exist_ok=True)
    gov = Govc(host, port, user, password)
    set_status(running=True, task_id=task_id, db=vm_name, percent=2, phase="connect",
               message="Подключение к %s" % host)
    info = gov.connect()
    log("Сервер: %s, версия %s" % (info.get("full") or host, info.get("version") or ""))
    rc, out = gov.run(["vm.info", "-json", "-vm.ipath", vm], timeout=90, quiet=True)
    if rc != 0:
        raise RuntimeError("Виртуальная машина «%s» не найдена. %s" % (vm_name, human_govc(out, password)))
    meta = parse_vm_info(out, vm)
    if meta.get("name"):
        vm_name = meta.get("name")
    need = int(meta.get("bytes") or 0)
    free = free_bytes(nas)
    if need and free and free < need:
        raise RuntimeError("На томе свободно %s, у машины занято %s. Для полной копии места не хватает." % (human_bytes(free), human_bytes(need)))
    power = str(meta.get("power") or "").lower()
    snap = ""
    work = os.path.join(nas, ".vmware-work-%s-%s" % (os.getpid(), int(time.time())))
    os.makedirs(work, exist_ok=True)
    begun = time.time()
    noted = [0]
    try:
        if power != "poweredoff":
            snap = "syno-%s" % datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
            _pause_note = "На паузе. Снимок машины остаётся до продолжения или отмены."
            set_status(running=True, task_id=task_id, db=vm_name, percent=8, phase="snap",
                       message="Снимок «%s». Машина продолжает работать." % vm_name)
            log("Снимок %s машины «%s», без памяти" % (snap, vm_name))
            args = ["snapshot.create", "-vm.ipath", vm, "-m=false", "-d", "Synology VMware Backup"]
            args.append("-q=true" if task.get("quiesce") else "-q=false")
            args.append(snap)
            rc, out = gov.run(args, timeout=3600)
            if rc != 0 and task.get("quiesce"):
                log("Подготовка гостевой системы не удалась, снимок без неё: %s" % human_govc(out, password))
                args = ["snapshot.create", "-vm.ipath", vm, "-m=false", "-q=false", "-d", "Synology VMware Backup", snap]
                rc, out = gov.run(args, timeout=3600)
            if rc != 0:
                snap = ""
                raise RuntimeError("Не удалось создать снимок: %s" % human_govc(out, password))
        else:
            log("Машина «%s» выключена, снимок не требуется" % vm_name)

        def tick_export():
            elapsed = max(0, int(time.time() - begun - _paused_total))
            size = dir_size(work)
            message = "Выгрузка «%s» идёт %s. Записано %s." % (vm_name, clock_of(elapsed), human_bytes(size))
            set_status(running=True, task_id=task_id, db=vm_name, percent=min(70, 15 + elapsed // 60),
                       phase="export", message=message)
            if elapsed - noted[0] >= 60:
                noted[0] = elapsed
                log(message)

        set_status(running=True, task_id=task_id, db=vm_name, percent=12, phase="export",
                   message="Выгрузка «%s»" % vm_name)
        log("Выгрузка «%s»" % vm_name)
        exp = ["export.ovf", "-vm.ipath", vm, "-f=true", "-sha=0", "-name", safe_vm(vm_name)]
        if snap:
            exp.extend(["-snapshot", snap])
        exp.append(work)
        rc, out = gov.run_watched(exp, 86400, tick_export)
        if rc != 0:
            raise RuntimeError("Не удалось выгрузить машину: %s" % human_govc(out, password))
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        dest = os.path.join(nas, "%s_%s.ova.gz" % (safe_vm(vm_name), stamp))
        log("Архивация в %s" % os.path.basename(dest))

        def on_archive(size):
            elapsed = max(0, int(time.time() - begun - _paused_total))
            message = "Архивация «%s» идёт %s. Архив %s." % (vm_name, clock_of(elapsed), human_bytes(size))
            set_status(running=True, task_id=task_id, db=vm_name, percent=min(95, 75 + elapsed // 120),
                       phase="archive", message=message)
            if elapsed - noted[0] >= 60:
                noted[0] = elapsed
                log(message)

        set_status(running=True, task_id=task_id, db=vm_name, percent=75, phase="archive",
                   message="Архивация «%s»" % vm_name)
        archive_ova(work, dest, on_archive)
        log("Архив на NAS: %s (%s)" % (dest, human_bytes(os.path.getsize(dest))))
        rotate(task, nas, vm_name)
        set_status(running=True, task_id=task_id, db=vm_name, percent=98, phase="archive",
                   message="Копия сохранена: %s" % dest)
    finally:
        ignore_control()
        _pause_note = "На паузе"
        clear_control(task_id)
        if snap:
            log("Удаление снимка %s" % snap)
            set_status(running=True, task_id=task_id, db=vm_name, percent=96, phase="snap",
                       message="Удаление снимка «%s». Диски сводятся." % vm_name)
            try:
                rc, out = gov.run(["snapshot.remove", "-vm.ipath", vm, snap], timeout=7200)
                if rc != 0:
                    log("Снимок не удалён: %s. Удалите его в vSphere, иначе диск машины будет расти." % human_govc(out, password))
                else:
                    log("Снимок удалён")
            except Exception as exc:
                log("Снимок не удалён: %s. Удалите его в vSphere, иначе диск машины будет расти." % exc)
        remove_tree(work)


def restore_job(job):
    job = open_task(job)
    src = os.path.realpath(job.get("ova") or "")
    low = src.lower()
    if not src.startswith("/volume") or not os.path.isfile(src) or not (low.endswith(".ova") or low.endswith(".ova.gz")):
        raise RuntimeError("файл копии недоступен")
    host = job.get("host") or ""
    port = str(job.get("port") or "443")
    user = job.get("user") or ""
    password = job.get("pass") or ""
    vm_name = (job.get("vm_name") or "restored").strip()
    if not valid_label(vm_name):
        raise RuntimeError("Укажите имя новой виртуальной машины")
    task_id = job.get("task_id") or ""
    datastore = (job.get("datastore") or "").strip()
    esx_host = (job.get("esx_host") or "").strip()
    network = (job.get("network") or "").strip()
    if not datastore:
        raise RuntimeError("Укажите хранилище")
    for label, value in (("хранилище", datastore), ("хост", esx_host), ("сеть", network)):
        if value and not valid_label(value, 300):
            raise RuntimeError("Недопустимое значение: %s" % label)
    set_status(running=True, task_id=task_id, db=vm_name, percent=5, phase="restore",
               message="Восстановление в «%s»" % vm_name)
    update_task_result(task_id, "run", "Восстановление")
    log("Восстановление %s в «%s» на %s" % (os.path.basename(src), vm_name, host))
    unpacked = ""
    temporary = False
    begun = time.time()
    noted = [0]
    try:
        def on_unpack(size):
            set_status(running=True, task_id=task_id, db=vm_name, percent=8, phase="unpack",
                       message="Распаковка, %s" % human_bytes(size))
        unpacked, temporary = unpack_archive(src, on_unpack)
        gov = Govc(host, port, user, password)
        info = gov.connect()
        log("Сервер назначения: %s" % (info.get("full") or host))
        args = ["import.ova", "-name", vm_name]
        if datastore:
            args.extend(["-ds", datastore])
        if esx_host:
            if esx_host.startswith("/"):
                args.extend(["-host.ipath", esx_host])
            else:
                args.extend(["-host", esx_host])
        if network:
            args.extend(["-net", network])
        args.append(unpacked)

        def tick():
            elapsed = max(0, int(time.time() - begun - _paused_total))
            message = "Восстановление идёт %s. Диски записываются в хранилище." % clock_of(elapsed)
            set_status(running=True, task_id=task_id, db=vm_name, percent=min(90, 15 + elapsed // 60),
                       phase="restore", message=message)
            if elapsed - noted[0] >= 60:
                noted[0] = elapsed
                log(message)

        set_status(running=True, task_id=task_id, db=vm_name, percent=15, phase="restore",
                   message="Восстановление «%s»" % vm_name)
        rc, out = gov.run_watched(args, 86400, tick)
        if rc != 0:
            raise RuntimeError("Не удалось восстановить машину: %s" % human_govc(out, password))
        if job.get("power_on"):
            rc, out = gov.run(["find", "/", "-type", "m", "-name", vm_name], timeout=90, quiet=True)
            paths = [line.strip() for line in out.splitlines() if line.strip().startswith("/")]
            if rc == 0 and len(paths) == 1:
                prc, pout = gov.run(["vm.power", "-on", "-vm.ipath", paths[0]], timeout=600)
                if prc == 0:
                    log("Машина включена")
                else:
                    log("Машина создана, но не включилась: %s" % human_govc(pout, password))
            else:
                log("Машина создана. Включить её автоматически не удалось, сделайте это в vSphere.")
        log("Восстановление завершено: %s на %s" % (vm_name, host))
        notify("Восстановление завершено: %s на %s" % (vm_name, host))
        set_status(running=False, task_id=task_id, db=vm_name, percent=100, phase="done",
                   message="Восстановление завершено: %s" % vm_name)
        update_task_result(task_id, "ok", "Восстановление завершено")
    finally:
        ignore_control()
        clear_control(task_id)
        if temporary:
            remove_file(unpacked)


def book_name(task):
    raw = task.get("file_prefix") or ("job" + re.sub(r"\D", "", str(task.get("id") or ""))[-12:])
    safe = re.sub(r"[^A-Za-z0-9_-]", "", str(raw))[:40] or "job"
    return safe + ".vmwarebackup.json"


def _stamp_of(name):
    found = re.search(r"_(\d{8})_(\d{6})\.ova", name)
    if not found:
        return "", name
    ymd, hms = found.group(1), found.group(2)
    label = "%s.%s.%s %s:%s" % (ymd[6:8], ymd[4:6], ymd[0:4], hms[0:2], hms[2:4])
    return ymd + hms, label


def collect_archives(folder, task):
    rows = []
    if not folder or not os.path.isdir(folder):
        return rows
    prefix = safe_vm(task.get("vm_name") or "") + "_"
    try:
        names = os.listdir(folder)
    except OSError:
        return rows
    for name in names:
        low = name.lower()
        if not (low.endswith(".ova") or low.endswith(".ova.gz")):
            continue
        if prefix != "_" and not name.startswith(prefix):
            continue
        path = os.path.join(folder, name)
        if not os.path.isfile(path):
            continue
        stamp, label = _stamp_of(name)
        rows.append({"file": name, "label": label, "size": os.path.getsize(path), "stamp": stamp})
    rows.sort(key=lambda item: item.get("stamp") or "", reverse=True)
    return rows


def _task_from_disk(task):
    tid = str(task.get("id") or "")
    try:
        with open(TASKS, encoding="utf-8") as handle:
            tasks = json.load(handle)
    except Exception:
        return dict(task)
    for item in tasks:
        if str(item.get("id")) == tid:
            return item
    return dict(task)


def book_key():
    return hashlib.sha256(_BOOK_SECRET).digest()


def _key_candidates():
    keys = [book_key()]
    path = os.path.join(VAR, "book.key")
    try:
        if os.path.isfile(path) and os.path.getsize(path) >= 32:
            local = open(path, "rb").read()[:32]
            if local not in keys:
                keys.append(local)
    except OSError:
        pass
    return keys


def seal_task(task):
    out = dict(task or {})
    key = book_key()
    for name in _SECRET:
        value = out.get(name)
        if value in (None, "", "********"):
            continue
        text = str(value)
        if text.startswith("enc1."):
            continue
        try:
            out[name] = "enc1." + lic.aes_seal(text, key)
        except Exception:
            pass
    return out


def open_task(task):
    out = dict(task or {})
    keys = None
    for name in _SECRET:
        value = str(out.get(name) or "")
        if not value.startswith("enc1."):
            continue
        if keys is None:
            keys = _key_candidates()
        plain = None
        token = value[5:]
        for key in keys:
            try:
                plain = lic.aes_open(token, key)
            except Exception:
                plain = None
            if plain is not None:
                break
        out[name] = plain if plain is not None else ""
    return out


def secrets_opened(raw, opened):
    for name in _SECRET:
        token = str((raw or {}).get(name) or "")
        if token.startswith("enc1.") and not str((opened or {}).get(name) or ""):
            return False
    return True


def _vm_list(task):
    if task.get("vm"):
        return [str(task.get("vm")).strip()]
    return [str(item).strip() for item in (task.get("vms") or []) if str(item).strip()]


def normalize_tasks(tasks):
    out = []
    changed = False
    for task in tasks:
        vms = _vm_list(task)
        if len(vms) <= 1:
            item = dict(task)
            if vms and item.get("vm") != vms[0]:
                item["vm"] = vms[0]
                changed = True
            if "vms" in item:
                item.pop("vms", None)
                changed = True
            out.append(item)
            continue
        changed = True
        for index, vm in enumerate(vms):
            item = dict(task)
            item.pop("vms", None)
            item["vm"] = vm
            item["vm_name"] = vm.rstrip("/").split("/")[-1]
            if index:
                item["id"] = "%s_%s" % (task.get("id"), index)
                item["name"] = "%s — %s" % (task.get("name") or "Задание", item["vm_name"])
                item["file_prefix"] = "job" + re.sub(r"\D", "", str(item["id"]))[-12:]
                item["last_status"] = ""
                item["last_run"] = ""
                item["last_message"] = ""
            out.append(item)
    return out, changed


def _save_tasks(tasks):
    os.makedirs(VAR, exist_ok=True)
    lock = open(TASKS + ".lock", "a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        tmp = "%s.%s.tmp" % (TASKS, os.getpid())
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(tasks, handle, ensure_ascii=False, indent=2)
        os.replace(tmp, TASKS)
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


def prepare_store():
    global _prepared
    if _prepared:
        return
    try:
        with open(TASKS, encoding="utf-8") as handle:
            tasks = json.load(handle)
    except Exception:
        _prepared = True
        return
    if not isinstance(tasks, list):
        _prepared = True
        return
    tasks, changed = normalize_tasks(tasks)
    if changed:
        try:
            _save_tasks(tasks)
        except Exception:
            pass
    for task in tasks:
        try:
            write_task_book(open_task(task))
        except Exception:
            pass
    _prepared = True


def write_task_book(task):
    folder = os.path.realpath(task.get("nas_dir") or "")
    if not folder.startswith("/volume"):
        return ""
    fresh = _task_from_disk(task)
    if not fresh.get("nas_dir"):
        fresh["nas_dir"] = folder
    if not fresh.get("file_prefix"):
        fresh["file_prefix"] = task.get("file_prefix") or ("job" + re.sub(r"\D", "", str(fresh.get("id") or ""))[-12:])
    if not fresh.get("vm_name"):
        fresh["vm_name"] = task.get("vm_name") or ""
    os.makedirs(folder, exist_ok=True)
    payload = {
        "kind": "synology-vmware-backup-task",
        "version": 1,
        "task": seal_task(fresh),
        "archives": collect_archives(folder, fresh),
    }
    dest = os.path.join(folder, book_name(fresh))
    tmp = dest + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
    os.replace(tmp, dest)
    log("Файл задания записан рядом с копиями: %s" % os.path.basename(dest))
    return dest


def read_books(folder):
    folder = os.path.realpath(folder or "")
    if not folder.startswith("/volume") or not os.path.isdir(folder):
        return []
    found = []
    try:
        names = os.listdir(folder)
    except OSError:
        return []
    for name in names:
        if not name.endswith(".vmwarebackup.json"):
            continue
        path = os.path.join(folder, name)
        try:
            with open(path, encoding="utf-8") as handle:
                data = json.load(handle)
        except Exception:
            continue
        if isinstance(data, dict) and data.get("kind") == "synology-vmware-backup-task" and isinstance(data.get("task"), dict):
            found.append(data)
    return found


def main():
    if len(sys.argv) > 2 and sys.argv[1] == "--restore":
        req = sys.argv[2]
        task_id = ""
        try:
            with open(req, encoding="utf-8") as handle:
                job = json.load(handle)
            task_id = job.get("task_id") or ""
            use_log(task_id)
            if not mark_running(task_id):
                log("Задание уже выполняется, восстановление не запущено")
                return 1
            clear_control(task_id)
            try:
                restore_job(job)
                return 0
            except JobStopped:
                log("Копирование отменено")
                notify("Восстановление отменено")
                update_task_result(task_id, "cancel", "Отменено")
                set_status(running=False, task_id=task_id, db=job.get("vm_name") or "", percent=0, phase="cancel", message="Отменено")
                return 0
            finally:
                clear_control(task_id)
                clear_running(task_id)
        except Exception as exc:
            log("Ошибка восстановления: %s" % exc)
            notify("Ошибка восстановления: %s" % exc)
            update_task_result(task_id, "error", "Ошибка восстановления: %s" % exc)
            set_status(running=False, task_id=task_id, percent=0, phase="error", message="Ошибка восстановления: %s" % exc)
            return 1
        finally:
            remove_file(req)
    only = sys.argv[1] if len(sys.argv) > 1 else ""
    try:
        with open(TASKS, encoding="utf-8") as handle:
            tasks = json.load(handle)
    except Exception as exc:
        log("Нет задач: %s" % exc)
        return 1
    rc = 0
    for task in tasks:
        if only and str(task.get("id")) != only:
            continue
        name = task.get("name") or task.get("vm_name") or task.get("host") or "task"
        task = open_task(task)
        use_log(task.get("id"))
        if not mark_running(task.get("id")):
            log("Задание «%s» уже выполняется, повторный запуск пропущен" % name)
            continue
        try:
            clear_control(task.get("id"))
            log("=== %s ===" % name)
            update_task_result(task.get("id"), "run", "Выполняется")
            set_status(running=True, task_id=task.get("id"), db=task.get("vm_name") or "", percent=0,
                       phase="start", message="Запуск «%s»" % name)
            task_rc = 0
            cancelled = False
            try:
                if not task.get("vm"):
                    raise RuntimeError("В задании не выбрана виртуальная машина")
                backup_vm(task)
            except JobStopped:
                cancelled = True
            except Exception as exc:
                task_rc = 1
                log("Ошибка: %s" % exc)
            if cancelled:
                log("Копирование отменено")
                notify("Задание «%s» отменено" % name)
                update_task_result(task.get("id"), "cancel", "Отменено")
                set_status(running=False, task_id=task.get("id"), db=task.get("vm_name") or "", percent=0,
                           phase="cancel", message="Отменено")
            elif task_rc:
                rc = 1
                log("Готово с ошибками")
                notify("Задание «%s»: готово с ошибками" % name)
                update_task_result(task.get("id"), "error", "Готово с ошибками")
                set_status(running=False, task_id=task.get("id"), db=task.get("vm_name") or "", percent=100,
                           phase="error", message="Готово с ошибками")
            else:
                log("Готово без ошибок")
                notify("Задание «%s»: готово без ошибок" % name)
                update_task_result(task.get("id"), "ok", "Готово без ошибок")
                set_status(running=False, task_id=task.get("id"), db=task.get("vm_name") or "", percent=100,
                           phase="done", message="Готово без ошибок")
            try:
                write_task_book(task)
            except Exception as exc:
                log("Не удалось записать файл задания рядом с копиями: %s" % exc)
        finally:
            clear_control(task.get("id"))
            clear_running(task.get("id"))
    return rc


if __name__ == "__main__":
    sys.exit(main())

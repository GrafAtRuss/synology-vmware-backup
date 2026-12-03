#!/usr/bin/env python3
import hashlib, json, os, subprocess, datetime, re, glob, time, threading, fcntl, sys, pwd
import lic
import backup as books
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

VAR = "/var/packages/VmwareBackup/var"
TARGET = "/var/packages/VmwareBackup/target"
TASKS = os.path.join(VAR, "tasks.json")
LOG = os.path.join(VAR, "backup.log")
PORT = 8090


def files_intact():
    folder = os.path.dirname(os.path.abspath(__file__))
    manifest = os.path.join(folder, "manifest.json")
    try:
        with open(manifest, encoding="utf-8") as handle:
            expected = json.load(handle)
    except Exception:
        return False
    if not isinstance(expected, dict) or not expected:
        return False
    for name, digest in expected.items():
        if "/" in name or name.startswith("."):
            return False
        path = os.path.join(folder, name)
        try:
            data = open(path, "rb").read()
        except OSError:
            return False
        if hashlib.sha256(data).hexdigest() != digest:
            return False
    return True


INTACT = files_intact()


def drop_root():
    if os.geteuid() != 0:
        return
    try:
        user = pwd.getpwnam("VmwareBackup")
    except KeyError:
        return
    try:
        os.initgroups(user.pw_name, user.pw_gid)
    except Exception:
        os.setgid(user.pw_gid)
    os.setuid(user.pw_uid)
    os.environ["HOME"] = VAR
    os.environ["USERPROFILE"] = VAR


os.makedirs(VAR, exist_ok=True)


def log(msg):
    try:
        with open(LOG, "a", encoding="utf-8") as handle:
            handle.write("%s %s\n" % (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass


def read_tasks():
    if not os.path.exists(TASKS):
        return []
    try:
        with open(TASKS, encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def write_tasks(tasks):
    lock = open(TASKS + ".lock", "a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            alive = set(str(item) for item in books.alive_ids())
        except Exception:
            alive = set()
        current = {str(task.get("id")): task for task in read_tasks()}
        for task in tasks:
            old = current.get(str(task.get("id") or "")) or {}
            fresh = old.get("last_status")
            if fresh in ("ok", "error", "cancel") and task.get("last_status") in ("run", "", None) and str(task.get("id") or "") not in alive:
                task["last_status"] = fresh
                if old.get("last_message"):
                    task["last_message"] = old.get("last_message")
                if old.get("last_run"):
                    task["last_run"] = old.get("last_run")
        tmp = "%s.%s.tmp" % (TASKS, os.getpid())
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(tasks, handle, ensure_ascii=False, indent=2)
        os.replace(tmp, TASKS)
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


def task_busy(task_id):
    try:
        alive = set(str(item) for item in books.alive_ids())
    except Exception:
        return False
    return str(task_id or "") in alive


def vm_env():
    env = os.environ.copy()
    env["HOME"] = VAR
    env["USERPROFILE"] = VAR
    return env


def start_backup(task_id):
    if task_busy(task_id):
        return False
    subprocess.Popen([os.path.join(TARGET, "bin/backup.sh"), str(task_id or "")], env=vm_env())
    return True


def _state_of(task_id):
    path = os.path.join(VAR, "state", books._safe_id(task_id) + ".json")
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def heal_stuck():
    try:
        alive = set(str(item) for item in books.alive_ids())
    except Exception:
        return
    now = time.time()
    lock = open(TASKS + ".lock", "a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        tasks = read_tasks()
        changed = False
        for task in tasks:
            if task.get("last_status") != "run":
                continue
            tid = str(task.get("id") or "")
            if tid in alive:
                continue
            state = _state_of(tid)
            phase = state.get("phase") or ""
            try:
                updated = float(state.get("updated") or 0)
            except (TypeError, ValueError):
                updated = 0
            if phase == "done":
                task["last_status"] = "ok"
                task["last_message"] = state.get("message") or "Готово без ошибок"
                changed = True
                continue
            if phase == "cancel":
                task["last_status"] = "cancel"
                task["last_message"] = "Отменено"
                changed = True
                continue
            if not updated or now - updated < 120:
                continue
            task["last_status"] = "error"
            task["last_message"] = state.get("message") or "Задание прервалось. Если архив уже лежит в папке, его можно восстановить."
            changed = True
        if not changed:
            return
        tmp = "%s.%s.tmp" % (TASKS, os.getpid())
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(tasks, handle, ensure_ascii=False, indent=2)
        os.replace(tmp, TASKS)
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


def collect_status():
    try:
        alive = set(str(item) for item in books.alive_ids())
    except Exception:
        alive = set()
    folder = os.path.join(VAR, "state")
    rows = []
    if os.path.isdir(folder):
        for name in sorted(os.listdir(folder)):
            if not name.endswith(".json"):
                continue
            try:
                with open(os.path.join(folder, name), encoding="utf-8") as handle:
                    row = json.load(handle)
            except Exception:
                continue
            if not isinstance(row, dict):
                continue
            tid = str(row.get("task_id") or "")
            phase = row.get("phase") or ""
            row["running"] = tid in alive and phase not in ("done", "error", "cancel")
            rows.append(row)
    active = [row for row in rows if row.get("running")]
    primary = {}
    if active:
        primary = max(active, key=lambda row: row.get("updated") or 0)
    elif rows:
        primary = max(rows, key=lambda row: row.get("updated") or 0)
    return {
        "running": bool(active),
        "jobs": rows,
        "task_id": primary.get("task_id") or "",
        "db": primary.get("db") or "",
        "percent": int(primary.get("percent") or 0),
        "phase": primary.get("phase") or "",
        "message": primary.get("message") or "",
        "updated": primary.get("updated") or 0,
    }


def task_log_path(task_id):
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", str(task_id or ""))
    if not safe:
        return LOG
    return os.path.join(VAR, "logs", safe + ".log")


def browse(path):
    skip_prefix = ("@", ".", "#")
    path = path or "/"
    if path in ("", "/"):
        items = []
        for vol in sorted(glob.glob("/volume*")):
            if os.path.isdir(vol) and not os.path.islink(vol):
                items.append({"name": os.path.basename(vol), "path": vol})
        return {"path": "/", "parent": "", "items": items}
    path = os.path.realpath(path)
    if not path.startswith("/volume"):
        return {"path": "/", "parent": "", "items": [], "error": "Можно выбирать только папки на томах"}
    parent = os.path.dirname(path)
    if not parent.startswith("/volume"):
        parent = "/"
    if not os.path.isdir(path):
        return {"path": path, "parent": parent, "items": [], "error": "Папка не найдена"}
    try:
        names = sorted(os.listdir(path), key=str.lower)
    except OSError:
        return {"path": path, "parent": parent, "items": [], "error": "Нет доступа к %s. Пользователю пакета VmwareBackup нужны права чтения и записи. Нажмите «Выдать доступ» или откройте Панель управления → Общая папка → Разрешения → Системные внутренние пользователи." % path}
    items = []
    for name in names:
        if name.startswith(skip_prefix) or name in ("lost+found",):
            continue
        full = os.path.join(path, name)
        if os.path.isdir(full) and not os.path.islink(full):
            items.append({"name": name, "path": full})
    return {"path": path, "parent": parent, "items": items}


def list_versions(directory, vm_name):
    directory = os.path.realpath(directory or "")
    if not directory.startswith("/volume") or not os.path.isdir(directory):
        return {"versions": [], "error": "Папка задачи недоступна"}
    safe = books.safe_vm(vm_name or "")
    rx = re.compile(r"^" + re.escape(safe) + r"_(\d{8})_(\d{6})\.ova(\.gz)?$")
    versions = []
    try:
        names = os.listdir(directory)
    except OSError as exc:
        return {"versions": [], "error": "Нет доступа: %s" % exc}
    for name in names:
        match = rx.match(name)
        if not match:
            continue
        full = os.path.join(directory, name)
        if not os.path.isfile(full):
            continue
        ymd, hms = match.group(1), match.group(2)
        label = "%s.%s.%s %s:%s" % (ymd[6:8], ymd[4:6], ymd[0:4], hms[0:2], hms[2:4])
        versions.append({"path": full, "label": label, "size": os.path.getsize(full), "stamp": ymd + hms})
    versions.sort(key=lambda item: item["stamp"], reverse=True)
    return {"versions": versions}


def make_dir(parent, name):
    parent = os.path.realpath(parent or "")
    if not parent.startswith("/volume") or not os.path.isdir(parent):
        return {"ok": False, "msg": "Сначала откройте папку на томе"}
    name = (name or "").strip()
    if not name or name in (".", "..") or "/" in name or "\\" in name or len(name) > 64:
        return {"ok": False, "msg": "Недопустимое имя папки"}
    dest = os.path.join(parent, name)
    try:
        os.makedirs(dest, exist_ok=True)
    except OSError as exc:
        return {"ok": False, "msg": "Не удалось создать папку: %s" % exc}
    return {"ok": True, "path": dest}


def js_day(now):
    return (now.weekday() + 1) % 7


def task_due(task, now):
    if task.get("sched_on") is False or task.get("enabled") is False:
        return False
    days = task.get("days")
    if not isinstance(days, list) or not days:
        days = [0, 1, 2, 3, 4, 5, 6]
    if js_day(now) not in [int(day) for day in days]:
        return False
    hour = int(task.get("hour") or 0)
    minute = int(task.get("min") or 0)
    repeat = int(task.get("repeat") or 0)
    if repeat <= 0:
        return now.hour == hour and now.minute == minute
    until_h = int(task.get("until_hour") if task.get("until_hour") is not None else 23)
    until_m = int(task.get("until_min") or 0)
    if now.minute != minute:
        return False
    if now.hour < hour or now.hour > until_h:
        return False
    if now.hour == until_h and now.minute > until_m:
        return False
    return (now.hour - hour) % repeat == 0


def scheduler_loop():
    last_file = os.path.join(VAR, "lastrun.json")
    next_license = 0
    while True:
        time.sleep(20)
        try:
            if time.time() >= next_license:
                lic.refresh(True)
                next_license = time.time() + 3600
        except Exception as exc:
            log("license: %s" % exc)
            next_license = time.time() + 3600
        try:
            now = datetime.datetime.now()
            slot = now.strftime("%Y%m%d%H%M")
            try:
                with open(last_file, encoding="utf-8") as handle:
                    done = json.load(handle)
            except Exception:
                done = {}
            changed = False
            for task in read_tasks():
                if not task_due(task, now):
                    continue
                key = "%s:%s" % (task.get("id"), slot)
                if done.get(key):
                    continue
                if task_busy(task.get("id")):
                    done[key] = True
                    changed = True
                    continue
                done[key] = True
                changed = True
                log("Расписание: запуск «%s»" % (task.get("name") or task.get("id")))
                start_backup(task.get("id"))
            if changed:
                keys = list(done)[-200:]
                done = {key: done[key] for key in keys}
                tmp = last_file + ".tmp"
                with open(tmp, "w", encoding="utf-8") as handle:
                    json.dump(done, handle)
                os.replace(tmp, last_file)
        except Exception as exc:
            log("scheduler: %s" % exc)


def task_by_id(task_id):
    for task in read_tasks():
        if str(task.get("id")) == str(task_id or ""):
            return task
    return None


def fill_secret(data, field):
    val = data.get(field) or ""
    if val and val != "********":
        if str(val).startswith("enc1."):
            return books.open_task({field: val}).get(field) or ""
        return val
    src = task_by_id(data.get("task_id"))
    if src and src.get(field):
        return books.open_task(src).get(field) or ""
    return "" if val == "********" else val


def import_folder(directory):
    folder = os.path.realpath(directory or "")
    found = books.read_books(folder)
    if not found:
        return {"ok": False, "msg": "В этой папке нет файла задания. Он создаётся сам рядом с архивами .ova.gz, когда задание сохранено."}
    prev = read_tasks()
    by_key = {}
    for task in prev:
        by_key[(task.get("file_prefix") or "", os.path.realpath(task.get("nas_dir") or ""))] = task
    names = {str(task.get("name") or "") for task in prev}
    added = []
    replaced = []
    ready = 0
    locked = False
    for book in found:
        raw = dict(book.get("task") or {})
        src = books.open_task(raw)
        src["_secrets_ok"] = books.secrets_opened(raw, src)
        if not src.get("host") or not src.get("nas_dir"):
            return {"ok": False, "msg": "В файле задания нет сервера или папки назначения."}
        src["nas_dir"] = folder
        key = (src.get("file_prefix") or "", folder)
        old = by_key.get(key)
        if old:
            src["id"] = old.get("id")
            src["name"] = old.get("name") or src.get("name")
            replaced.append(src)
        else:
            src["id"] = "%s-%s" % (int(time.time() * 1000), len(added))
            name = (src.get("name") or src.get("vm_name") or src.get("host") or "Задание").strip() or "Задание"
            if name in names:
                base = name
                name = base + " (копия)"
                n = 2
                while name in names:
                    name = "%s (копия %s)" % (base, n)
                    n += 1
            names.add(name)
            src["name"] = name
            src["last_status"] = ""
            src["last_run"] = ""
            src["last_message"] = ""
            added.append(src)
        for row in book.get("archives") or []:
            if os.path.isfile(os.path.join(folder, row.get("file") or "")):
                ready += 1
    merged = []
    replaced_ids = {str(task.get("id")) for task in replaced}
    for task in prev:
        if str(task.get("id")) in replaced_ids:
            continue
        merged.append(task)
    merged.extend(replaced)
    merged.extend(added)
    allowed, why = lic.allows_task_list(merged, prev)
    if not allowed:
        return {"ok": False, "msg": why}
    skip_book = set()
    for task in replaced + added:
        if task.pop("_secrets_ok", True) is False:
            locked = True
            skip_book.add(id(task))
    write_tasks(merged)
    for task in replaced + added:
        if id(task) in skip_book:
            continue
        try:
            books.write_task_book(task)
        except Exception:
            pass
    touched = replaced + added
    if len(touched) == 1:
        msg = "Задание «%s» подключено. Готовых копий в папке: %s. Их можно восстанавливать сразу." % (touched[0].get("name"), ready)
    else:
        msg = "Подключено заданий: %s. Готовых копий: %s." % (len(touched), ready)
    if locked:
        msg += " Логины и пароли в файле задания не прочитались."
    return {"ok": True, "msg": msg, "id": touched[0].get("id"), "count": len(touched), "archives": ready}


def connect_body(data):
    return books.Govc(
        data.get("host") or "",
        data.get("port") or "443",
        data.get("user") or "",
        fill_secret(data, "pass"),
    )


class H(BaseHTTPRequestHandler):
    def _send(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self._send(200, {"ok": True})

    def _body(self):
        n = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(n) if n else b"{}"
        try:
            return json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            return {}

    def do_GET(self):
        if not INTACT:
            self._send(503, {"ok": False, "integrity": False, "error": "Файлы пакета изменены. Установите пакет заново из Центра пакетов."})
            return
        path = urlparse(self.path).path
        if path == "/api/tasks":
            heal_stuck()
            try:
                books.prepare_store()
            except Exception:
                pass
            safe = []
            for task in read_tasks():
                item = dict(task)
                if item.get("pass"):
                    item["pass"] = "********"
                safe.append(item)
            self._send(200, {"tasks": safe, "govc": bool(books.govc_bin())})
            return
        if path == "/api/logs":
            query = parse_qs(urlparse(self.path).query)
            tid = (query.get("id") or [""])[0]
            target = task_log_path(tid) if tid else LOG
            text = ""
            if os.path.exists(target):
                with open(target, encoding="utf-8", errors="replace") as handle:
                    text = handle.read()[-30000:]
            self._send(200, {"logs": text})
            return
        if path == "/api/status":
            heal_stuck()
            self._send(200, collect_status())
            return
        if path == "/api/browse":
            query = parse_qs(urlparse(self.path).query)
            self._send(200, browse((query.get("path") or ["/"])[0]))
            return
        if path == "/api/versions":
            query = parse_qs(urlparse(self.path).query)
            self._send(200, list_versions((query.get("dir") or [""])[0], (query.get("vm") or [""])[0]))
            return
        if path == "/api/license":
            self._send(200, lic.refresh(False))
            return
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if not INTACT:
            self._send(503, {"ok": False, "integrity": False, "error": "Файлы пакета изменены. Установите пакет заново из Центра пакетов."})
            return
        path = urlparse(self.path).path
        data = self._body()
        if path == "/api/license":
            secret = (data.get("secret") or "").strip()
            hinted = (data.get("serial") or "").strip()
            if secret:
                self._send(200, lic.activate_offline(secret, hinted, data.get("key") or ""))
                return
            self._send(200, lic.refresh(True, data.get("key"), hinted))
            return
        if path == "/api/list_vms":
            try:
                listed = connect_body(data).list_vms()
            except Exception as exc:
                self._send(200, {"vms": [], "error": str(exc)})
                return
            self._send(200, listed)
            return
        if path == "/api/list_target":
            try:
                listed = connect_body(data).list_target()
            except Exception as exc:
                self._send(200, {"datastores": [], "hosts": [], "networks": [], "error": str(exc)})
                return
            self._send(200, listed)
            return
        if path == "/api/tasks":
            tasks = data.get("tasks")
            if not isinstance(tasks, list):
                self._send(400, {"error": "tasks required"})
                return
            tasks, _split = books.normalize_tasks(tasks)
            prev = {str(task.get("id")): task for task in read_tasks()}
            allowed, why = lic.allows_task_list(tasks, list(prev.values()))
            if not allowed:
                self._send(200, {"ok": False, "msg": why})
                return
            cleaned = []
            for task in tasks:
                tid = str(task.get("id") or "")
                old = prev.get(tid) or {}
                if task.get("pass") == "********" and old:
                    task["pass"] = old.get("pass", "")
                if not task.get("file_prefix"):
                    task["file_prefix"] = old.get("file_prefix") or ("job" + re.sub(r"\D", "", tid)[-12:] or "job")
                for key in ("last_status", "last_run", "last_message"):
                    if not task.get(key) and old.get(key):
                        task[key] = old.get(key)
                cleaned.append(task)
            write_tasks(cleaned)
            for task in cleaned:
                try:
                    books.write_task_book(task)
                except Exception as exc:
                    log("book: %s" % exc)
            gone = set(prev) - {str(task.get("id") or "") for task in cleaned}
            for tid in gone:
                try:
                    os.remove(task_log_path(tid))
                except OSError:
                    pass
            self._send(200, {"ok": True, "schedule": "Расписание выполняет служба пакета. Планировщик DSM не нужен."})
            return
        if path == "/api/control":
            action = (data.get("action") or "").strip().lower()
            tid = data.get("id") or ""
            if action not in ("pause", "resume", "cancel"):
                self._send(200, {"ok": False, "msg": "Неизвестная команда"})
                return
            ok, msg = ask_control(tid, action)
            if not ok:
                self._send(200, {"ok": False, "msg": msg or "Задание сейчас не выполняется."})
                return
            self._send(200, {"ok": True})
            return
        if path == "/api/backup":
            if not start_backup(data.get("id") or ""):
                self._send(200, {"ok": False, "msg": "Это задание уже выполняется."})
                return
            self._send(200, {"ok": True, "msg": "Резервное копирование запущено"})
            return
        if path == "/api/install":
            script = os.path.join(TARGET, "bin/install_govc.sh")
            try:
                proc = subprocess.run([script], capture_output=True, text=True, timeout=20, env=vm_env())
                err = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
                if proc.returncode == 0:
                    msg = "Подключение к vCenter и ESXi готово. Можно создавать задания."
                elif "не поддерживается" in err:
                    msg = "Эта модель NAS не может подключаться к vCenter и ESXi."
                else:
                    msg = "Не удалось подготовить подключение к vSphere. Перезапустите пакет."
                self._send(200, {"ok": proc.returncode == 0, "msg": msg})
            except Exception:
                self._send(200, {"ok": False, "msg": "Не удалось подготовить подключение к vSphere. Перезапустите пакет."})
            return
        if path == "/api/import":
            self._send(200, import_folder(data.get("dir") or ""))
            return
        if path == "/api/restore":
            if task_busy(data.get("task_id")):
                self._send(200, {"ok": False, "msg": "Это задание уже выполняется."})
                return
            ova = os.path.realpath(data.get("ova") or "")
            low = ova.lower()
            if not ova.startswith("/volume") or not os.path.isfile(ova) or not (low.endswith(".ova") or low.endswith(".ova.gz")):
                self._send(200, {"ok": False, "msg": "Выберите архив .ova.gz на томе NAS"})
                return
            data["pass"] = fill_secret(data, "pass")
            data["ova"] = ova
            if not (data.get("host") and data.get("user") and data.get("vm_name") and (data.get("datastore") or "").strip()):
                self._send(200, {"ok": False, "msg": "Заполните сервер, пользователя, имя новой машины и хранилище"})
                return
            req = os.path.join(VAR, "restore-%s.json" % int(time.time()))
            with open(req, "w", encoding="utf-8") as handle:
                json.dump(data, handle, ensure_ascii=False)
            subprocess.Popen([sys.executable, os.path.join(TARGET, "bin/backup.py"), "--restore", req], env=vm_env())
            self._send(200, {"ok": True, "msg": "Восстановление запущено. Ход — в журнале задания."})
            return
        if path == "/api/mkdir":
            self._send(200, make_dir(data.get("path") or "", data.get("name") or ""))
            return
        self._send(404, {"error": "not found"})

    def log_message(self, fmt, *args):
        return


def spawn_steer(user_name):
    if os.geteuid() != 0:
        return
    import signal as signal_mod
    folder = os.path.join(VAR, "run")
    try:
        os.makedirs(folder, exist_ok=True)
    except OSError:
        return
    pidfile = os.path.join(folder, "steer.pid")
    try:
        old = int(open(pidfile, encoding="utf-8").read().strip() or "0")
    except Exception:
        old = 0
    if old > 1 and old != os.getpid():
        try:
            os.kill(old, signal_mod.SIGTERM)
        except OSError:
            pass
    try:
        pid = os.fork()
    except OSError:
        return
    if pid != 0:
        sock = os.path.join(folder, "steer.sock")
        for _ in range(50):
            if os.path.exists(sock):
                break
            time.sleep(0.02)
        return
    try:
        os.setsid()
    except OSError:
        pass
    try:
        with open(pidfile, "w", encoding="utf-8") as handle:
            handle.write(str(os.getpid()))
    except OSError:
        pass
    try:
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        libc.prctl(1, int(signal_mod.SIGTERM))
    except Exception:
        pass
    try:
        _steer_loop(user_name)
    finally:
        os._exit(0)


def _steer_loop(user_name):
    import socket
    path = os.path.join(VAR, "run", "steer.sock")
    try:
        os.remove(path)
    except OSError:
        pass
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        srv.bind(path)
    except OSError:
        return
    try:
        user = pwd.getpwnam(user_name)
        os.chown(path, 0, user.pw_gid)
        os.chmod(path, 0o660)
    except Exception:
        try:
            os.chmod(path, 0o666)
        except OSError:
            pass
    srv.listen(4)
    srv.settimeout(1.0)
    while True:
        if os.getppid() == 1:
            break
        try:
            conn, _addr = srv.accept()
        except socket.timeout:
            continue
        except OSError:
            break
        try:
            conn.settimeout(30)
            raw = b""
            while b"\n" not in raw and len(raw) < 8000:
                chunk = conn.recv(1024)
                if not chunk:
                    break
                raw += chunk
            try:
                data = json.loads(raw.decode("utf-8").split("\n", 1)[0] or "{}")
            except Exception:
                data = {}
            try:
                ok, msg = books.apply_control(data.get("id") or "", data.get("action") or "")
            except Exception as exc:
                ok, msg = False, str(exc)
            try:
                conn.sendall(json.dumps({"ok": bool(ok), "msg": msg or ""}, ensure_ascii=False).encode("utf-8"))
            except OSError:
                pass
        finally:
            try:
                conn.close()
            except OSError:
                pass
    try:
        os.remove(path)
    except OSError:
        pass


def ask_control(task_id, action):
    import socket
    path = os.path.join(VAR, "run", "steer.sock")
    if os.path.exists(path):
        try:
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            client.settimeout(7200 if action == "cancel" else 60)
            client.connect(path)
            client.sendall(json.dumps({"id": task_id, "action": action}, ensure_ascii=False).encode("utf-8") + b"\n")
            raw = b""
            while len(raw) < 16000:
                chunk = client.recv(1024)
                if not chunk:
                    break
                raw += chunk
            client.close()
            data = json.loads(raw.decode("utf-8") or "{}")
            return bool(data.get("ok")), data.get("msg") or ""
        except Exception:
            pass
    try:
        return books.apply_control(task_id, action)
    except Exception as exc:
        return False, str(exc)


if __name__ == "__main__":
    spawn_steer("VmwareBackup")
    drop_root()
    os.makedirs(VAR, exist_ok=True)
    os.makedirs(os.path.join(VAR, "logs"), exist_ok=True)
    threading.Thread(target=scheduler_loop, daemon=True).start()
    try:
        ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
    except Exception as exc:
        log("webui: %s" % exc)
        raise

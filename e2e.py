import concurrent.futures
import hashlib
import json
import os
import random
import resource
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

BINARY = os.path.abspath("./stent")
PARALLEL = 4
THREADS = os.environ.get("THREADS", "")
FUZZ_SECONDS = float(os.environ.get("FUZZ_SECONDS", "10"))


class Reader:
    def __init__(self, sock):
        self.sock = sock
        self.data = b""

    def more(self):
        got = self.sock.recv(65536)
        self.data += got
        return bool(got)

    def until(self, mark):
        while mark not in self.data:
            if not self.more():
                return None
        head, self.data = self.data.split(mark, 1)
        return head

    def take(self, n):
        while len(self.data) < n:
            if not self.more():
                raise EOFError(f"{len(self.data)} of {n} bytes")
        out, self.data = self.data[:n], self.data[n:]
        return out

    def chunk(self):
        line = self.until(b"\r\n")
        if line is None:
            raise EOFError("no more chunks")
        size = int(line, 16)
        body = self.take(size)
        assert self.take(2) == b"\r\n"
        return body


class App:
    def __init__(self, name, family=socket.AF_INET, port=0):
        self.name = name
        self.family = family
        self.sock = socket.socket(family)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("::1" if family == socket.AF_INET6 else "127.0.0.1", port))
        self.sock.listen(512)
        self.port = self.sock.getsockname()[1]
        self.connections = []
        self.seen = []
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.connections.append(conn)
            threading.Thread(target=self.serve, args=(conn,), daemon=True).start()

    def stop(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()
        for conn in self.connections:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            conn.close()

    def serve(self, conn):
        try:
            reader = Reader(conn)
            while self.answer(conn, reader):
                pass
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def answer(self, conn, reader):
        head = reader.until(b"\r\n\r\n")
        if head is None:
            return False
        lines = head.decode("latin-1").split("\r\n")
        method, target, _ = lines[0].split(" ")
        headers = [tuple(line.split(": ", 1)) for line in lines[1:]]
        low = {k.lower(): v for k, v in headers}
        self.seen.append(f"{method} {target}")
        path = target.split("?")[0]
        if path.endswith("/die"):
            return False
        if path.endswith("/never-reads"):
            time.sleep(3)
            return False
        digest, size = hashlib.sha1(), 0
        if low.get("transfer-encoding") == "chunked":
            while part := reader.chunk():
                digest.update(part)
                size += len(part)
        left = int(low.get("content-length", 0))
        while left:
            part = reader.take(min(left, 65536))
            digest.update(part)
            size += len(part)
            left -= len(part)

        def reply(body, extra=""):
            conn.sendall(f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n{extra}\r\n".encode() + (b"" if method == "HEAD" else body))

        if path.endswith("/echo"):
            reply(json.dumps({"line": lines[0], "headers": headers}).encode())
        elif path.endswith("/upload"):
            reply(f"{size} {digest.hexdigest()}".encode())
        elif path.endswith("/big"):
            reply(b"0123456789abcdef" * (int(target.split("?")[1]) // 16))
        elif path.endswith("/slow"):
            time.sleep(float(target.split("?")[1]))
            reply(self.name.encode())
        elif path.endswith("/events"):
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n")
            for i in range(4):
                conn.sendall(b"7\r\ndata %d\n\r\n" % i)
                time.sleep(0.25)
            conn.sendall(b"0\r\n\r\n")
        elif path.endswith("/until-close"):
            conn.sendall(b"HTTP/1.0 200 OK\r\n\r\n" + b"z" * 100000)
            return False
        elif path.endswith("/cut"):
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\nshort")
            return False
        elif path.endswith("/reset"):
            conn.sendall(b"HTTP/1.1 200 OK\r\n\r\npart")
            time.sleep(0.2)
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            return False
        elif path.endswith("/bare-101"):
            conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n\r\n")
            time.sleep(0.2)
            return False
        elif path.endswith("/one-shot"):
            reply(self.name.encode())
            return False
        elif path.endswith("/garbage"):
            conn.sendall(b"what is this\r\n\r\n")
            return False
        elif path.endswith("/ws"):
            assert low["upgrade"] == "websocket"
            conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\nhello")
            while reader.data or reader.more():
                conn.sendall(reader.data.upper())
                reader.data = b""
            return False
        else:
            reply(self.name.encode(), "Server: app\r\n")
        return True


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Stent:
    def __init__(self, routes, files=None, limit=None, listen=":{port}", hard=None):
        self.dir = tempfile.TemporaryDirectory(prefix="my site ")
        self.port = free_port()
        self.threads = THREADS
        self.conf = os.path.join(self.dir.name, "stent.conf")
        self.listen = listen.format(port=self.port)
        for name, data in (files or {}).items():
            path = os.path.join(self.dir.name, name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:
                f.write(data)
        self.write(routes)
        self.log = open(os.path.join(self.dir.name, "log"), "w+")
        prepare = (lambda: resource.setrlimit(resource.RLIMIT_NOFILE, (limit, hard or resource.getrlimit(resource.RLIMIT_NOFILE)[1]))) if limit else None
        self.out = open(os.path.join(self.dir.name, "out"), "w+")
        self.proc = subprocess.Popen([BINARY, self.conf], stdout=self.out, stderr=self.log, preexec_fn=prepare)
        wait_for(lambda: "listening on" in self.said(), "start")

    def write(self, routes):
        fresh = self.conf + ".new"
        with open(fresh, "w") as f:
            f.write(self.listen + "\n" + routes + "\n" + (f"threads {self.threads}\n" if self.threads and "threads" not in routes else ""))
        os.rename(fresh, self.conf)

    def said(self):
        with open(self.log.name) as f:
            return f.read()

    def printed(self):
        with open(self.out.name) as f:
            return f.read().splitlines()

    def __enter__(self):
        return self

    def __exit__(self, kind, value, trace):
        if kind:
            print(self.said())
        alive = self.proc.poll() is None
        if alive:
            self.proc.send_signal(signal.SIGTERM)
        code = self.proc.wait(10)
        self.log.close()
        self.out.close()
        self.dir.cleanup()
        if not kind:
            assert code == 0, f"exit code {code}"

    def connect(self):
        s = socket.create_connection(("127.0.0.1", self.port), 10)
        s.settimeout(20)
        return s

    def ask(self, target, host="h", method="GET", headers="", body=b"", sock=None):
        own = sock is None
        s = sock or self.connect()
        try:
            length = f"Content-Length: {len(body)}\r\n" if body else ""
            s.sendall(f"{method} {target} HTTP/1.1\r\nHost: {host}\r\n{length}{headers}\r\n".encode() + body)
            return read_reply(Reader(s), method == "HEAD")
        finally:
            if own:
                s.close()


def read_reply(reader, bare=False):
    head = reader.until(b"\r\n\r\n")
    if head is None:
        raise EOFError("no reply")
    lines = head.decode("latin-1").split("\r\n")
    headers = {k.lower(): v for k, v in (line.split(": ", 1) for line in lines[1:])}
    status = int(lines[0].split(" ")[1])
    if bare or status in (204, 304) or status < 200:
        return status, headers, b""
    if headers.get("transfer-encoding") == "chunked":
        body = b""
        while part := reader.chunk():
            body += part
    elif "content-length" in headers:
        body = reader.take(int(headers["content-length"]))
    else:
        while reader.more():
            pass
        body = reader.data
    return status, headers, body


def opens(port):
    try:
        socket.create_connection(("127.0.0.1", port), 1).close()
    except OSError:
        return False
    return True


def wait_for(check, what, seconds=5):
    end = time.time() + seconds
    while time.time() < end:
        if check():
            return
        time.sleep(0.02)
    raise AssertionError(f"timed out: {what}")


def equal(got, want):
    assert got == want, f"got {got!r}, want {want!r}"


def routes_by_host_and_path():
    one, two = App("one"), App("two")
    with Stent(f"one.localhost -> {one.port}\n*.wild.localhost -> {two.port}\none.localhost/api -> {two.port}\nlocalhost/files -> ./public", {"public/a.txt": b"file"}) as s:
        equal(s.ask("/", "one.localhost:80")[2], b"one")
        equal(s.ask("/", "ONE.localhost.")[2], b"one")
        equal(s.ask("/api/x", "one.localhost")[2], b"two")
        equal(s.ask("/apix", "one.localhost")[2], b"one")
        equal(s.ask("/", "a.b.wild.localhost")[2], b"two")
        equal(s.ask("/files/a.txt", "localhost")[2], b"file")
        status, headers, body = s.ask("/files", "localhost")
        equal((status, headers["location"]), (301, "/files/"))
        status, _, body = s.ask("/x", "nobody")
        equal(status, 404)
        assert b"no route for nobody/x" in body, body


def the_app_sees_the_real_request():
    app = App("app")
    with Stent(f"* -> {app.port}") as s:
        status, headers, body = s.ask("/a%20b//echo?q=%2f", "site:81", headers="Cookie: a=1\r\nCookie: b=2\r\nX-Forwarded-For: 5.5.5.5\r\nX-Forwarded-Proto: https\r\n")
        seen = json.loads(body)
        equal(seen["line"], "GET /a%20b//echo?q=%2f HTTP/1.1")
        pairs = [tuple(p) for p in seen["headers"]]
        for want in [("Host", "site:81"), ("X-Forwarded-For", "5.5.5.5, 127.0.0.1"), ("X-Forwarded-Proto", "https"), ("X-Forwarded-Host", "site:81"), ("Cookie", "a=1"), ("Cookie", "b=2")]:
            assert want in pairs, (want, pairs)
        equal(s.ask("/")[1]["server"], "app")


def load_is_shared_and_failures_are_hidden():
    apps = [App("a"), App("b"), App("c")]
    with Stent("* -> " + " ".join(str(a.port) for a in apps)) as s:
        names = [s.ask("/")[2] for _ in range(60)]
        for name in (b"a", b"b", b"c"):
            assert names.count(name) >= 10, names
        port = apps[1].port
        apps[1].stop()
        names = [s.ask("/")[2] for _ in range(60)]
        assert b"b" not in names and set(names) == {b"a", b"c"}, names
        wait_for(lambda: f"localhost:{port} is not answering" in s.said(), "notice about the failure")
        equal(s.said().count("is not answering"), 1)
        back = App("b", port=port)
        wait_for(lambda: s.ask("/")[2] == b"b", "return of the target", 12)
        wait_for(lambda: s.ask("/")[0] == 200 and f"localhost:{port} answers again" in s.said(), "notice about the return", 12)
        back.stop()


def a_stopped_app_is_named_and_comes_back_at_once():
    app = App("app")
    with Stent(f"* -> {app.port}") as s:
        equal(s.ask("/")[0], 200)
        app.stop()
        status, headers, body = s.ask("/")
        equal(status, 502)
        assert f"localhost:{app.port} is not answering".encode() in body, body
        assert headers["content-type"].startswith("text/plain")
        again = App("again", port=app.port)
        equal(s.ask("/")[2], b"again")
        again.stop()


def an_app_on_ipv6_only_is_found():
    app = App("six", socket.AF_INET6)
    with Stent(f"* -> {app.port}") as s:
        for _ in range(3):
            equal(s.ask("/")[2], b"six")
        app.stop()
        four = App("four", port=app.port)
        equal(s.ask("/")[2], b"four")
        four.stop()


def own_address():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 9))
            own = probe.getsockname()[0]
        except OSError:
            return None
    return None if own.startswith("127.") else own


def only_listed_neighbours_are_believed():
    app, own = App("app"), own_address()
    if not own:
        print("     (skipped, there is no network)")
        return
    with Stent(f"* -> {app.port}", listen=f"{own}:{{port}}") as s:
        with socket.create_connection((own, s.port), 5) as c:
            c.settimeout(5)

            def visitor():
                body = s.ask("/echo", sock=c, headers="X-Forwarded-For: 5.5.5.5\r\n")[2]
                return dict(json.loads(body)["headers"])["X-Forwarded-For"]

            equal(visitor(), own)
            s.write(f"* -> {app.port}\ntrust {own}")
            wait_for(lambda: visitor() == f"5.5.5.5, {own}", "the trust", 2)
            s.write(f"* -> {app.port}")
            wait_for(lambda: visitor() == own, "the end of the trust", 2)


def the_port_is_open_on_both_loopbacks_only():
    app = App("app")
    with Stent(f"* -> {app.port}") as s:
        with socket.create_connection(("::1", s.port), 5) as six:
            six.sendall(b"GET / HTTP/1.1\r\nHost: h\r\n\r\n")
            equal(read_reply(Reader(six))[2], b"app")
        own = own_address()
        if not own:
            return
        try:
            socket.create_connection((own, s.port), 2).close()
        except OSError:
            return
        raise AssertionError(f"the port is open on {own}")


def websockets_pass_both_ways():
    app = App("app")
    with Stent(f"* -> {app.port}") as s:
        with s.connect() as c:
            c.sendall(b"GET /ws HTTP/1.1\r\nHost: h\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n\r\nearly")
            reader = Reader(c)
            head = reader.until(b"\r\n\r\n").lower()
            assert b" 101 " in head and b"upgrade: websocket" in head, head
            equal(reader.take(10), b"helloEARLY")
            for i in range(50):
                c.sendall(b"ping%d" % i)
                equal(reader.take(len(b"ping%d" % i)), b"PING%d" % i)
            blob = b"x" * 3_000_000
            threading.Thread(target=c.sendall, args=(blob,), daemon=True).start()
            equal(reader.take(len(blob)), blob.upper())


def events_arrive_as_they_happen():
    app = App("app")
    with Stent(f"* -> {app.port}") as s:
        with s.connect() as c:
            began = time.time()
            c.sendall(b"GET /events HTTP/1.1\r\nHost: h\r\n\r\n")
            reader = Reader(c)
            reader.until(b"\r\n\r\n")
            times = []
            while part := reader.chunk():
                times.append(time.time() - began)
            equal(len(times), 4)
            assert times[0] < 0.2 and times[1] - times[0] > 0.15, times


def big_bodies_survive():
    app = App("app")
    with Stent(f"* -> {app.port}") as s:
        blob = random.Random(1).randbytes(20_000_000)
        want = f"{len(blob)} {hashlib.sha1(blob).hexdigest()}".encode()
        equal(s.ask("/upload", method="POST", body=blob)[2], want)
        with s.connect() as c:
            c.sendall(b"PUT /upload HTTP/1.1\r\nHost: h\r\nTransfer-Encoding: chunked\r\n\r\n")
            for at in range(0, len(blob), 70_001):
                part = blob[at:at + 70_001]
                c.sendall(b"%x\r\n" % len(part) + part + b"\r\n")
            c.sendall(b"0\r\n\r\n")
            equal(read_reply(Reader(c))[2], want)
        equal(s.ask("/big?32000000")[2], b"0123456789abcdef" * 2_000_000)
        equal(s.ask("/until-close")[2], b"z" * 100000)
        equal(s.ask("/big?1600", method="HEAD")[1]["content-length"], "1600")
        with s.connect() as c:
            c.sendall(b"POST /upload HTTP/1.1\r\nHost: h\r\nContent-Length: 5\r\nExpect: 100-continue\r\n\r\n")
            reader = Reader(c)
            assert b" 100 " in reader.until(b"\r\n\r\n")
            c.sendall(b"12345")
            assert read_reply(reader)[2].startswith(b"5 ")


def a_slow_reader_does_not_fill_memory():
    app = App("app")
    with Stent(f"* -> {app.port}") as s:
        with s.connect() as c:
            c.sendall(b"GET /big?320000000 HTTP/1.1\r\nHost: h\r\n\r\n")
            time.sleep(1.5)
            kilobytes = int(subprocess.check_output(["ps", "-o", "rss=", "-p", str(s.proc.pid)]))
            assert kilobytes < 40_000, f"{kilobytes} KB"


def broken_apps_give_clear_errors():
    app = App("app")
    with Stent(f"* -> {app.port}\ngone -> {free_port()}") as s:
        status, _, body = s.ask("/die")
        assert status == 502 and b"closed the connection without an answer" in body, body
        status, _, body = s.ask("/garbage")
        assert status == 502 and b"broken answer" in body, body
        for path in ("/cut", "/reset"):
            try:
                s.ask(path)
            except EOFError:
                continue
            raise AssertionError(f"the answer to {path} looked complete")
        with s.connect() as c:
            c.sendall(b"POST /x HTTP/1.1\r\nHost: gone\r\nContent-Length: 1000\r\nExpect: 100-continue\r\n\r\n")
            reader = Reader(c)
            equal(read_reply(reader)[0], 100)
            status, headers, _ = read_reply(reader)
            equal((status, headers["connection"]), (502, "close"))
        equal(s.ask("/bare-101", headers="Connection: Upgrade\r\nUpgrade: websocket\r\n")[0], 502)
        equal(s.ask("/")[0], 200)


def an_order_is_not_sent_twice():
    apps = [App("a"), App("b")]
    with Stent(f"* -> {apps[0].port} {apps[1].port}") as s:
        equal(s.ask("/die", method="POST", body=b"order")[0], 502)
        equal(sum(len(a.seen) for a in apps), 1)
        equal(s.ask("/die")[0], 502)
        equal(sum(a.seen.count("GET /die") for a in apps), 2)


def connections_are_kept_and_stale_ones_replaced():
    app = App("app")
    with Stent(f"* -> {app.port}") as s:
        with s.connect() as c:
            for _ in range(50):
                equal(s.ask("/", sock=c)[2], b"app")
            equal(len(app.connections), 1)
            for _ in range(30):
                equal(s.ask("/one-shot", sock=c)[2], b"app")
            c.sendall(b"GET /one HTTP/1.1\r\nHost: h\r\n\r\nGET /two HTTP/1.1\r\nHost: h\r\n\r\n")
            reader = Reader(c)
            equal([read_reply(reader)[0], read_reply(reader)[0]], [200, 200])


def a_long_answer_on_a_kept_connection_is_not_cut():
    app = App("app")
    with Stent(f"* -> {app.port}") as s:
        with s.connect() as c:
            equal(s.ask("/", sock=c)[0], 200)
            equal(s.ask("/slow?4.5", sock=c)[0], 200)
            equal(len(app.connections), 1)


def requests_sent_at_once_are_all_answered():
    with Stent("* -> ./public", {"public/a.txt": b"file"}) as s:
        with s.connect() as c:
            c.settimeout(3)
            c.sendall(b"GET /a.txt HTTP/1.1\r\nHost: h\r\n\r\n" * 200)
            reader = Reader(c)
            for _ in range(200):
                equal(read_reply(reader)[2], b"file")


def files_are_served_whole_and_in_parts():
    blob = random.Random(2).randbytes(5_000_000)
    with Stent("* -> ./public", {"public/index.html": b"<h1>hi</h1>", "public/big.bin": blob, "public/.env": b"secret"}) as s:
        status, headers, body = s.ask("/")
        equal((status, headers["content-type"], body), (200, "text/html; charset=utf-8", b"<h1>hi</h1>"))
        status, headers, body = s.ask("/big.bin")
        equal(hashlib.sha1(body).digest(), hashlib.sha1(blob).digest())
        equal(s.ask("/big.bin", headers=f"If-None-Match: {headers['etag']}\r\n")[0], 304)
        status, headers, body = s.ask("/big.bin", headers="Range: bytes=1000000-3999999\r\n")
        equal((status, body == blob[1000000:4000000]), (206, True))
        equal(s.ask("/.env")[0], 404)
        equal(s.ask("/", method="POST", body=b"x")[0], 405)
        with s.connect() as c:
            c.sendall(b"HEAD /bad% HTTP/1.1\r\nHost: h\r\n\r\n")
            reader = Reader(c)
            equal((read_reply(reader, True)[0], reader.more(), reader.data), (400, False, b""))


def one_page_apps_and_stripped_paths_work():
    app = App("app")
    with Stent(f"* -> ./dist spa\n/api -> {app.port} strip", {"dist/index.html": b"page", "dist/app.js": b"code"}) as s:
        equal(s.ask("/users/7")[2], b"page")
        equal(s.ask("/app.js")[2], b"code")
        equal(s.ask("/gone.js")[0], 404)
        equal(json.loads(s.ask("/api/v1/echo?a=b")[2])["line"], "GET /v1/echo?a=b HTTP/1.1")
        equal(s.printed(), [])


def every_request_is_logged_once():
    app = App("app")
    with Stent(f"* -> {app.port}\nsite/f -> ./public\nlog", {"public/a.txt": b"file"}) as s:
        with s.connect() as c:
            s.ask("/x?y=1", "site:80", sock=c)
            s.ask("/f/a.txt", "site", sock=c)
            s.ask("/slow?0.5", "site", sock=c, headers="X-Forwarded-For: 9.9.9.9\r\n")
        s.ask("/die", "site")
        with s.connect() as c:
            c.sendall(b"nonsense\r\n\r\n")
            read_reply(Reader(c))
        with s.connect() as c:
            c.sendall(b"GET /slow?1 HTTP/1.1\r\nHost: site\r\n\r\n")
            time.sleep(0.2)
        with s.connect() as c:
            c.sendall(b"GET /ws HTTP/1.1\r\nHost: site\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n\r\n")
            Reader(c).take(10)
        wait_for(lambda: len(s.printed()) >= 7, "seven lines")
        time.sleep(0.2)
        lines = [line.split(" ") for line in s.printed()]
        equal(len(lines), 7)
        assert all(len(line) == 9 for line in lines), lines
        name = f"localhost:{app.port}"
        got = [(line[2], line[3], line[4], line[5], line[8].split("/", 1)[0] or line[8][line[8].rindex("/"):]) for line in lines]
        for want in [
            ("127.0.0.1", "GET", "site:80/x?y=1", "200", name),
            ("127.0.0.1", "GET", "site/f/a.txt", "200", "/public"),
            ("9.9.9.9", "GET", "site/slow?0.5", "200", name),
            ("127.0.0.1", "GET", "site/die", "502", name),
            ("127.0.0.1", "-", "-", "400", "-"),
            ("127.0.0.1", "GET", "site/slow?1", "499", name),
            ("127.0.0.1", "GET", "site/ws", "101", name),
        ]:
            assert want in got, (want, got)
        slow = next(line for line in lines if line[4] == "site/slow?0.5")
        assert 450 <= int(slow[7][:-2]) <= 900, slow


def an_unread_log_does_not_stop_the_work():
    app = App("app")
    folder = tempfile.TemporaryDirectory()
    port = free_port()
    conf = os.path.join(folder.name, "stent.conf")
    with open(conf, "w") as f:
        f.write(f":{port}\n* -> {app.port}\nlog\n")
    proc = subprocess.Popen([BINARY, conf], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        wait_for(lambda: opens(port), "start")
        with socket.create_connection(("127.0.0.1", port), 3) as c:
            reader = Reader(c)
            for _ in range(200):
                c.sendall(b"GET /?" + b"x" * 8000 + b" HTTP/1.1\r\nHost: h\r\n\r\n")
                equal(read_reply(reader)[0], 200)
            lines = [proc.stdout.readline() for _ in range(200)]
            assert all(line.count(b" GET ") == 1 and line.endswith(b"\n") for line in lines), "a broken log line"
            for _ in range(200):
                c.sendall(b"GET /?" + b"x" * 8000 + b" HTTP/1.1\r\nHost: h\r\n\r\n")
                equal(read_reply(reader)[0], 200)
        proc.send_signal(signal.SIGTERM)
        equal(proc.wait(3), 0)
    finally:
        proc.kill()
        folder.cleanup()


def saving_the_file_applies_it_without_lost_requests():
    one, two = App("one"), App("two")
    with Stent(f"* -> {one.port}") as s:
        stop, faults, count = threading.Event(), [], [0]

        def load():
            with s.connect() as c:
                while not stop.is_set():
                    try:
                        status, _, body = s.ask("/", sock=c)
                        count[0] += 1
                        if status != 200 or body not in (b"one", b"two"):
                            faults.append((status, body))
                    except Exception as error:
                        faults.append(repr(error))
                        return

        slow = concurrent.futures.ThreadPoolExecutor(1).submit(s.ask, "/slow?2.5")
        threads = [threading.Thread(target=load) for _ in range(8)]
        for t in threads:
            t.start()
        s.write(f"* -> {two.port}")
        wait_for(lambda: s.ask("/")[2] == b"two", "new settings", 3)
        s.write("* -> nonsense")
        wait_for(lambda: "the previous settings stay in use" in s.said(), "complaint", 3)
        assert "stent.conf:2: \"nonsense\" is not a port" in s.said(), s.said()
        equal(s.ask("/")[2], b"two")
        s.write(f"* -> {one.port}")
        wait_for(lambda: s.ask("/")[2] == b"one", "repaired settings", 3)
        equal(slow.result()[2], b"one")
        stop.set()
        for t in threads:
            t.join()
        assert not faults and count[0] > 100, (faults[:3], count)


def a_new_number_of_threads_waits_for_a_restart():
    app = App("app")
    with Stent(f"* -> {app.port}") as s:
        s.write(f"* -> {app.port}\nlater -> {app.port}")
        wait_for(lambda: "2 routes" in s.said(), "new settings", 3)
        assert "after a restart" not in s.said(), s.said()
        s.threads = "7"
        s.write(f"* -> {app.port}")
        wait_for(lambda: "the number of threads changes only after a restart" in s.said(), "notice", 3)
        equal(s.ask("/")[2], b"app")


def a_new_port_opens_and_the_old_one_closes():
    app = App("app")
    with Stent(f"* -> {app.port}") as s:
        old = s.port
        kept, half = s.connect(), s.connect()
        equal(s.ask("/", sock=kept)[0], 200)
        half.sendall(b"GET / HTTP/1.1\r\nHost:")
        s.port = free_port()
        s.listen = f":{s.port}"
        s.write(f"* -> {app.port}")

        def moved():
            try:
                return s.ask("/")[2] == b"app"
            except OSError:
                return False

        wait_for(moved, "new port", 3)

        wait_for(lambda: not opens(old), "the old port to close", 1)
        for c in (kept, half):
            equal(c.recv(1), b"")
            c.close()


def saving_again_retries_a_config_that_failed():
    app = App("app")
    with Stent(f"* -> {app.port}") as s:
        s.write("* -> ./later")
        wait_for(lambda: "there is no folder" in s.said(), "the refusal", 2)
        os.mkdir(os.path.join(s.dir.name, "later"))
        s.write("* -> ./later")
        wait_for(lambda: s.ask("/")[0] == 404, "the folder", 2)


def an_edit_of_the_same_size_and_time_is_noticed():
    one, two = App("one"), App("two")
    with Stent(f"* -> {one.port}") as s:
        when = os.stat(s.conf)
        s.write(f"* -> {two.port}")
        os.utime(s.conf, ns=(when.st_atime_ns, when.st_mtime_ns))
        wait_for(lambda: s.ask("/")[2] == b"two", "the new app", 2)


def a_hopeless_file_limit_is_explained():
    app = App("app")
    with Stent(f"* -> {app.port}") as s:
        got = subprocess.run([BINARY, s.conf], capture_output=True, text=True, timeout=10, preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_NOFILE, (63, 63)))
        assert got.returncode == 1 and "only 63 open files" in got.stderr, got


def a_busy_port_is_explained():
    app = App("app")
    with Stent(f"* -> {app.port}") as s:
        got = subprocess.run([BINARY, s.conf], capture_output=True, text=True, timeout=10)
        assert got.returncode == 1 and "the port is busy" in got.stderr, got


def many_connections_fit_under_a_small_file_limit():
    app = App("app")
    with Stent(f"* -> {app.port}", limit=256) as s:
        clients = [s.connect() for _ in range(600)]
        for i, c in enumerate(clients):
            c.sendall(b"GET /slow?2 HTTP/1.1\r\nHost: h\r\n\r\n")
            if i % 50 == 49:
                time.sleep(0.05)
        wait_for(lambda: len(app.connections) == 600, "600 requests at once", 1)
        for c in clients:
            equal(read_reply(Reader(c))[2], b"app")
            c.close()


def a_full_house_gives_up_idle_connections_first():
    one, two = App("one"), App("two")
    with Stent(f"h/a -> {one.port}\nh/b -> {two.port}\nthreads 1", limit=82, hard=82) as s:
        clients = [s.connect() for _ in range(8)]
        for c in clients:
            c.sendall(b"GET /a/slow?0.5 HTTP/1.1\r\nHost: h\r\n\r\n")
        for c in clients:
            equal(read_reply(Reader(c))[2], b"one")
        equal(s.ask("/b", sock=clients[0])[2], b"two")
        for c in clients:
            c.close()


def closing_the_terminal_stops_it():
    app = App("app")
    with Stent(f"* -> {app.port}") as s:
        s.proc.send_signal(signal.SIGHUP)
        s.proc.wait(5)
        s.proc.returncode = 0


def a_crowd_reuses_connections_to_the_app():
    app = App("app")
    with Stent(f"* -> {app.port}") as s:
        clients = [s.connect() for _ in range(400)]
        for _ in range(4):
            for i, c in enumerate(clients):
                c.sendall(b"GET /slow?0.5 HTTP/1.1\r\nHost: h\r\n\r\n")
                if i % 50 == 49:
                    time.sleep(0.03)
            for c in clients:
                equal(read_reply(Reader(c))[2], b"app")
        assert len(app.connections) <= 400, f"{len(app.connections)} connections for 400 clients"


def stopping_politely_finishes_the_work():
    app = App("app")
    with Stent(f"* -> {app.port}") as s:
        with concurrent.futures.ThreadPoolExecutor(1) as pool:
            slow = pool.submit(s.ask, "/slow?1")
            time.sleep(0.3)
            s.proc.send_signal(signal.SIGQUIT)
            time.sleep(0.2)
            assert not opens(s.port), "still accepting"
            equal(slow.result()[2], b"app")
        s.proc.wait(5)


ATTACKS = {
    "two lengths": (b"POST / HTTP/1.1\r\nHost: h\r\nContent-Length: 5\r\nContent-Length: 6\r\n\r\nhello!", 400),
    "length and chunks": (b"POST / HTTP/1.1\r\nHost: h\r\nContent-Length: 5\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n", 400),
    "odd encoding": (b"POST / HTTP/1.1\r\nHost: h\r\nTransfer-Encoding: xchunked\r\n\r\n0\r\n\r\n", (400, 501)),
    "space before colon": (b"GET / HTTP/1.1\r\nHost: h\r\nX : y\r\n\r\n", 400),
    "folded header": (b"GET / HTTP/1.1\r\nHost: h\r\nX: y\r\n z\r\n\r\n", 400),
    "two hosts": (b"GET / HTTP/1.1\r\nHost: h\r\nHost: j\r\n\r\n", 400),
    "no host": (b"GET / HTTP/1.1\r\n\r\n", 400),
    "bare newline": (b"GET / HTTP/1.1\nHost: h\n\n", 400),
    "bad chunk size": (b"POST / HTTP/1.1\r\nHost: h\r\nTransfer-Encoding: chunked\r\n\r\nzz\r\n", 400),
    "above the root": (b"GET /../../etc/passwd HTTP/1.1\r\nHost: h\r\n\r\n", 400),
    "zero byte": (b"GET /a%00b HTTP/1.1\r\nHost: h\r\n\r\n", 400),
    "tunnel request": (b"CONNECT a:1 HTTP/1.1\r\nHost: a:1\r\n\r\n", (400, 501)),
    "huge header": (b"GET / HTTP/1.1\r\nHost: h\r\nX: " + b"a" * 70000 + b"\r\n\r\n", (400, 431, None)),
}


def attacks_are_refused_and_noise_does_not_break_it():
    app = App("app")
    with Stent(f"* -> {app.port}\nh/f -> ./public", {"public/a.txt": b"file"}) as s:
        for name, (data, want) in ATTACKS.items():
            before = len(app.seen)
            with s.connect() as c:
                try:
                    c.sendall(data)
                    status = read_reply(Reader(c))[0]
                except (OSError, EOFError):
                    status = None
            assert status == want or isinstance(want, tuple) and status in want, (name, status)
            assert len(app.seen) == before or name == "bad chunk size", name
        seeds = [data for data, _ in ATTACKS.values()] + [
            b"GET /f/a.txt HTTP/1.1\r\nHost: h\r\nRange: bytes=1-2\r\nIf-None-Match: \"x\"\r\n\r\n",
            b"POST /upload HTTP/1.1\r\nHost: h\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n0\r\n\r\n",
            b"GET /ws HTTP/1.1\r\nHost: h\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n\r\nabc",
            b"GET / HTTP/1.1\r\nHost: h\r\n\r\nHEAD /big?160 HTTP/1.1\r\nHost: h\r\n\r\n",
        ]
        end = time.time() + FUZZ_SECONDS

        def noise(seed):
            dice, sent = random.Random(seed), 0
            while time.time() < end:
                data = bytearray(dice.choice(seeds))
                for _ in range(dice.randint(1, 6)):
                    at = dice.randrange(len(data))
                    kind = dice.randrange(4)
                    if kind == 0:
                        data[at] = dice.randrange(256)
                    elif kind == 1:
                        del data[at:at + dice.randint(1, 8)]
                    elif kind == 2:
                        data[at:at] = dice.choice([b"\r\n", b"\0", b"%", b"..", b":", b" ", b"/", b"\xff", b"0", b"99999999999999999999"])
                    else:
                        data[at:at] = data[at:at + 30]
                    if not data:
                        data = bytearray(b"x")
                with s.connect() as c:
                    c.settimeout(0.05)
                    try:
                        cut = dice.randrange(len(data) + 1)
                        c.sendall(data[:cut])
                        c.sendall(data[cut:])
                        c.recv(4096)
                    except OSError:
                        pass
                sent += 1
            return sent

        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            total = sum(pool.map(noise, range(8)))
        assert s.proc.poll() is None, "stent died"
        equal(s.ask("/")[2], b"app")
        print(f"     ({total} noisy requests)")


CASES = [
    routes_by_host_and_path,
    the_app_sees_the_real_request,
    load_is_shared_and_failures_are_hidden,
    a_stopped_app_is_named_and_comes_back_at_once,
    an_app_on_ipv6_only_is_found,
    only_listed_neighbours_are_believed,
    the_port_is_open_on_both_loopbacks_only,
    websockets_pass_both_ways,
    events_arrive_as_they_happen,
    big_bodies_survive,
    a_slow_reader_does_not_fill_memory,
    broken_apps_give_clear_errors,
    an_order_is_not_sent_twice,
    connections_are_kept_and_stale_ones_replaced,
    a_long_answer_on_a_kept_connection_is_not_cut,
    requests_sent_at_once_are_all_answered,
    files_are_served_whole_and_in_parts,
    one_page_apps_and_stripped_paths_work,
    every_request_is_logged_once,
    an_unread_log_does_not_stop_the_work,
    saving_the_file_applies_it_without_lost_requests,
    a_new_number_of_threads_waits_for_a_restart,
    a_new_port_opens_and_the_old_one_closes,
    saving_again_retries_a_config_that_failed,
    an_edit_of_the_same_size_and_time_is_noticed,
    a_hopeless_file_limit_is_explained,
    a_busy_port_is_explained,
    many_connections_fit_under_a_small_file_limit,
    a_full_house_gives_up_idle_connections_first,
    closing_the_terminal_stops_it,
    a_crowd_reuses_connections_to_the_app,
    stopping_politely_finishes_the_work,
    attacks_are_refused_and_noise_does_not_break_it,
]


def run(case):
    began = time.time()
    try:
        case()
    except Exception as error:
        print(f"FAIL {case.__name__}: {type(error).__name__}: {str(error)[:600]}")
        return False
    print(f"ok   {case.__name__} {time.time() - began:.1f}s")
    return True


def run_apart(case):
    done = subprocess.run([sys.executable, __file__, case.__name__], capture_output=True, text=True, timeout=60)
    print(done.stdout + done.stderr, end="", flush=True)
    return done.returncode == 0


def main():
    if len(sys.argv) > 1:
        chosen = [case for case in CASES if case.__name__ in sys.argv[1:]]
        results = [run(case) for case in chosen]
    else:
        with concurrent.futures.ThreadPoolExecutor(PARALLEL) as pool:
            results = list(pool.map(run_apart, CASES))
        print(f"{sum(results)} of {len(results)} passed")
    sys.exit(0 if results and all(results) else 1)


if __name__ == "__main__":
    main()

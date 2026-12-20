"""Trial only: package installs without a network.

Outside: `serve(pipe, sid, hosts)` is an HTTPS CONNECT proxy with a list of allowed hosts, on a named pipe that only
the user and one AppContainer can open. Inside: `python pipeproxy.py PIPE COMMAND...` listens on the container's own
127.0.0.1, passes each connection to the pipe, and runs the command with HTTPS_PROXY pointing at itself."""
import _winapi
import ctypes as C
import os
import socket
import subprocess
import sys
import threading

DUPLEX_OVERLAPPED = 0x3 | 0x40000000


def pread(h) -> bytes:
    try:
        ov, err = _winapi.ReadFile(h, 65536, overlapped=True)
        n, err = ov.GetOverlappedResult(True)
        return bytes(ov.getbuffer())[:n]
    except OSError:
        return b""


def pwrite(h, data: bytes) -> None:
    while data:
        ov, err = _winapi.WriteFile(h, data, overlapped=True)
        n, err = ov.GetOverlappedResult(True)
        data = data[n:]


def relay(sock: socket.socket, h) -> None:
    def down():
        try:
            while data := pread(h):
                sock.sendall(data)
        except OSError:
            pass
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    t = threading.Thread(target=down, daemon=True)
    t.start()
    try:
        while data := sock.recv(65536):
            pwrite(h, data)
    except OSError:
        pass
    try:
        _winapi.CloseHandle(h)
    except OSError:
        pass
    sock.close()


class SA(C.Structure):
    _fields_ = [("n", C.c_uint32), ("sd", C.c_void_p), ("inherit", C.c_int)]


def serve(name: str, user_sid: str, sid: str, hosts: set, log: list) -> None:
    adv = C.WinDLL("advapi32", use_last_error=True)
    sd = C.c_void_p()
    sddl = f"D:P(A;;GA;;;{user_sid})(A;;GRGW;;;{sid})"
    if not adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(C.c_wchar_p(sddl), 1, C.byref(sd), None):
        raise C.WinError(C.get_last_error())
    sa = SA(C.sizeof(SA), sd, 0)

    def client(h):
        head = b""
        while b"\r\n\r\n" not in head:
            data = pread(h)
            if not data:
                return
            head += data
        verb, target = head.split(b" ")[:2]
        host, _, port = target.decode().rpartition(":")
        good = verb == b"CONNECT" and port == "443" and host in hosts
        log.append(("allowed " if good else "refused ") + target.decode())
        if not good:
            pwrite(h, b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            pread(h)
            _winapi.CloseHandle(h)
            return
        up = socket.create_connection((host, 443), 20)
        up.settimeout(None)
        pwrite(h, b"HTTP/1.1 200 OK\r\n\r\n")
        relay(up, h)

    def accept():
        first = 0x00080000
        while True:
            h = _winapi.CreateNamedPipe(name, DUPLEX_OVERLAPPED | first, 0, 255, 65536, 65536, 0, C.addressof(sa))
            first = 0
            try:
                _winapi.ConnectNamedPipe(h, overlapped=True).GetOverlappedResult(True)
            except OSError:
                pass
            threading.Thread(target=client, args=(h,), daemon=True).start()

    threading.Thread(target=accept, daemon=True).start()


def open_pipe(name: str):
    for _ in range(50):
        try:
            return _winapi.CreateFile(name, 0xC0000000, 0, 0, 3, 0x40000000, 0)
        except FileNotFoundError:
            pass
        except OSError as e:
            if e.winerror != 231:
                raise
        _winapi.WaitNamedPipe(name, 1000)
    raise OSError("pipe is busy")


if __name__ == "__main__":
    pipe, *argv = sys.argv[1:]
    srv = socket.create_server(("127.0.0.1", 0))

    def loop():
        while True:
            s, _ = srv.accept()
            try:
                threading.Thread(target=relay, args=(s, open_pipe(pipe)), daemon=True).start()
            except OSError as e:
                print("pipe:", e, file=sys.stderr, flush=True)
                s.close()

    threading.Thread(target=loop, daemon=True).start()
    url = f"http://127.0.0.1:{srv.getsockname()[1]}"
    env = {**os.environ, "HTTPS_PROXY": url, "HTTP_PROXY": url, "npm_config_https_proxy": url, "npm_config_proxy": url}
    sys.exit(subprocess.run(argv, env=env).returncode)

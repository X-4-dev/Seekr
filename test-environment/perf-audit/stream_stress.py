"""Open audio streams and drop them mid-body, from several threads, while
polling /health. Reports the first health failure (a hang or a death)."""
import socket
import sys
import threading
import time
import urllib.request

HOST, PORT = "127.0.0.1", 8765
SECONDS = int(sys.argv[1]) if len(sys.argv) > 1 else 180
PATHS = ["/ui/albums/1/stream?path=01%20Mysterons.wav",
         "/ui/albums/2/stream?path=02%20All%20Mine.wav",
         "/ui/albums/3/stream?path=01%20Angel.wav"]
stop = time.time() + SECONDS
opened = [0]
lock = threading.Lock()


def worker(n: int) -> None:
    i = 0
    while time.time() < stop:
        path = PATHS[(n + i) % len(PATHS)]
        i += 1
        try:
            s = socket.create_connection((HOST, PORT), timeout=5)
            rng = "" if i % 3 else f"Range: bytes={i * 1000}-\r\n"
            s.sendall((f"GET {path} HTTP/1.1\r\nHost: {HOST}\r\n"
                       f"X-API-Key: verifykey\r\n{rng}\r\n").encode())
            s.recv(2048 if i % 2 else 64)          # a little of the body
            if i % 4 == 0:                          # an RST, like a tab closing
                s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                             b"\x01\x00\x00\x00\x00\x00\x00\x00")
            s.close()
            with lock:
                opened[0] += 1
        except OSError:
            pass


threads = [threading.Thread(target=worker, args=(n,), daemon=True)
           for n in range(8)]
for t in threads:
    t.start()
fail = None
while time.time() < stop:
    t0 = time.time()
    try:
        urllib.request.urlopen(f"http://{HOST}:{PORT}/health", timeout=5).read()
    except Exception as e:                                   # noqa: BLE001
        fail = f"{time.strftime('%H:%M:%S')} health failed after " \
               f"{opened[0]} streams: {e!r}"
        break
    time.sleep(max(0, 1 - (time.time() - t0)))
print(fail or f"survived {SECONDS}s, {opened[0]} aborted streams")

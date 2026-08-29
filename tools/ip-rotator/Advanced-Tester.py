import requests
import time
import random
import threading
from collections import Counter, defaultdict

proxy = "http://100.64.10.26:3128"
proxies = {"http": proxy, "https": proxy}

# ----------------------------
# TEST CONFIG
# ----------------------------

IP_TEST_URLS = [
    "https://httpbin.org/ip",
    "https://www.cloudflare.com/cdn-cgi/trace"
]

SCRAPE_TEST_URLS = [
    "https://httpbin.org/anything",
    "https://www.cloudflare.com/cdn-cgi/trace"
]

HEADER_POOL = [
    {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "en-US,en;q=0.9",
    },
    {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 13_0)",
        "Accept": "text/html,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-GB,en;q=0.8",
    },
    {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64)",
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.5",
    }
]

# ----------------------------
# STATS
# ----------------------------

stats = {
    "total": 0,
    "errors": 0,
    "latencies": [],
    "ips": Counter(),
    "status": Counter(),
    "by_url": Counter()
}

lock = threading.Lock()

# ----------------------------
# HELPERS
# ----------------------------

def extract_ip(resp, url):
    # httpbin JSON
    if "httpbin.org/ip" in url or "httpbin.org/anything" in url:
        try:
            return resp.json().get("origin", "unknown")
        except:
            return "unknown"

    # Cloudflare trace (plain text)
    if "cdn-cgi/trace" in url:
        try:
            for line in resp.text.splitlines():
                if line.startswith("ip="):
                    return line.split("=", 1)[1]
        except:
            return "unknown"

    return "unknown"


def pick_test_case():
    # 50/50 mix of IP validation and scraping realism
    if random.random() < 0.5:
        return "ip", random.choice(IP_TEST_URLS)
    else:
        return "scrape", random.choice(SCRAPE_TEST_URLS)

# ----------------------------
# WORKER
# ----------------------------

def worker(i):
    global stats

    test_type, url = pick_test_case()
    headers = random.choice(HEADER_POOL)

    try:
        start = time.time()

        resp = requests.get(
            url,
            proxies=proxies,
            timeout=10,
            headers=headers
        )

        latency = round(time.time() - start, 3)

        ip = extract_ip(resp, url)

        with lock:
            stats["total"] += 1
            stats["latencies"].append(latency)
            stats["status"][resp.status_code] += 1
            stats["by_url"][url] += 1

            if ip != "unknown":
                stats["ips"][ip] += 1

        print(f"[{i}] {test_type.upper():7} | {ip:15} | {resp.status_code} | {latency:5}s | {url}")

    except Exception as e:
        with lock:
            stats["errors"] += 1
            stats["total"] += 1
        print(f"[{i}] ERROR   | {type(e).__name__} | {url}")

# ----------------------------
# RUNNER
# ----------------------------

def run(concurrency=10, rounds=5):
    threads = []

    print(f"\nStarting Proxy QA Test")
    print(f"Concurrency: {concurrency} | Rounds: {rounds}\n")

    for r in range(rounds):
        for i in range(concurrency):
            t = threading.Thread(target=worker, args=(r * concurrency + i,))
            threads.append(t)
            t.start()

        time.sleep(1)

    for t in threads:
        t.join()

    # ----------------------------
    # RESULTS
    # ----------------------------

    print("\n==================== RESULTS ====================\n")

    print(f"Total requests: {stats['total']}")
    print(f"Errors: {stats['errors']}")

    print(f"\nUnique exit IPs: {len(stats['ips'])}")
    for ip, count in stats["ips"].most_common():
        print(f"  {ip}: {count}")

    print("\nStatus codes:")
    for code, count in stats["status"].items():
        print(f"  {code}: {count}")

    print("\nTop URLs:")
    for url, count in stats["by_url"].most_common():
        print(f"  {count}x {url}")

    if stats["latencies"]:
        avg = sum(stats["latencies"]) / len(stats["latencies"])
        print(f"\nAvg latency: {round(avg, 3)}s")

# ----------------------------
# ENTRYPOINT
# ----------------------------

if __name__ == "__main__":
    run(concurrency=8, rounds=6)
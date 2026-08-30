import requests
import time

proxy = "http://100.64.10.26:3128"
proxies = {"http": proxy, "https": proxy}

# Grab real IP (added a timeout here too, just in case)
try:
    real_ip = requests.get("https://httpbin.org/ip", timeout=5).json()["origin"]
    print(f"Real IP: {real_ip}\n")
except requests.exceptions.RequestException:
    print("Error: Could not fetch real IP. Exiting.")
    exit()

retries = 3

for i in range(30):
    success = False

    # Inner loop for retries
    for attempt in range(retries):
        try:
            # Added timeout=5 so a dead proxy doesn't hang the script forever
            resp = requests.get("https://httpbin.org/ip", proxies=proxies, timeout=5)
            vpn_ip = resp.json()["origin"]
            match = "⚠️  LEAK" if vpn_ip == real_ip else "✓"
            print(f"Request {i+1}: {vpn_ip} {match}")

            success = True  # Mark as successful
            break           # Break out of the retry loop, move to next i

        except requests.exceptions.RequestException:
            # If it failed, wait 1 second before trying again (if we have retries left)
            if attempt < retries - 1:
                time.sleep(1)

    # If the inner loop finishes and success is still False, all retries failed
    if not success:
        print(f"Request {i+1}: Error - Proxy unreachable after {retries} attempts")
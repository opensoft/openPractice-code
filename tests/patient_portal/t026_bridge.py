"""Relay only fixed synthetic test controls over private pipes. Never log deliveries."""

if not __debug__:
    raise SystemExit("Portal browser checks require Python assertions.")

from contextlib import ExitStack
import json
import os
import subprocess as sp
import sys

bench, browser, *options = sys.argv[1:]
installed = options[:1] == ["--installed-healthlinc"]
assert options in (["--installed-healthlinc"], ["--installed-healthlinc", "--patient-first"], [], ["--patient-first"], ["--account-free"], ["--contact-window"], ["--claim-rehearsal"], ["--cancellation"], ["--household"],
                   ["--native-staff"], ["--no-healthlinc"], ["--idle"], ["--idle-default"], ["--delivery-timeout"])
assert bench.startswith("openpractice-registry-t026-") and browser == bench.removesuffix("-bench") + "-browser"
base = "/home/frappe/frappe-bench"
# Use the same Docker endpoint as the isolated host runner. A default
# local socket has no DOCKER_HOST. Named contexts also need the config path.
env = {key: os.environ[key] for key in (
    "PATH", "HOME", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "XDG_RUNTIME_DIR",
) if key in os.environ}


def companion():
    raw = sp.check_output(["docker", "exec", "--workdir", base + "/sites", bench,
                           base + "/env/bin/python", "-B", "/tmp/t026_healthlinc.py"],
                          env=env, text=True)
    return json.loads(raw)


with ExitStack() as stack:
    def start(args):
        item = sp.Popen(["docker", "exec", "-i", *args], stdin=sp.PIPE, stdout=sp.PIPE,
                        text=True, bufsize=1, env=env)
        stack.callback(item.wait, timeout=20)
        stack.callback(item.stdin.close)
        return item

    if installed:
        before = companion()
        print("STATS health_before", json.dumps(before), flush=True)
    ctrl = start(["--workdir", base + "/sites", bench, base + "/env/bin/python", "-B", "-u",
                  "/tmp/t026_control.py", *(options[1:] if installed else options)])
    for line in ctrl.stdout:
        if line.strip() == "READY":
            break
    else:
        raise RuntimeError("Site fixture did not initialize")
    print("STEP encrypted inbox and owner fixtures ready", flush=True)
    agent = start(["-e", "NODE_EXTRA_CA_CERTS=/tmp/ca.crt", browser, "/opt/isolated-pw/bin/python", "-B", "-u", "/tmp/t026_browser.py", *options])
    results = []
    for line in agent.stdout:
        if line.startswith("CONTROL "):
            command = line.split()[1]
            ctrl.stdin.write(command + "\n")
            ctrl.stdin.flush()
            value = ctrl.stdout.readline()
            if not value:
                raise RuntimeError("Control process ended")
            json.loads(value)
            agent.stdin.write(value)
            agent.stdin.flush()
        elif line.startswith("STEP "):
            print(line.rstrip(), flush=True)
        elif line.startswith("RESULT "):
            results.append(json.loads(line[7:]))
    browser_status = agent.wait(timeout=12)
    ctrl.stdin.close()
    assert ctrl.wait(timeout=12) == 0
    if options == ["--idle"]:
        restored, = [line.strip() for line in ctrl.stdout if line.startswith("IDLE RESTORED ")]
        print("STEP " + restored, flush=True)
    assert browser_status == 0
    result, = results
    if installed:
        after = companion()
        assert before == after
        assert [r["action"] for r in result["visit_help"]["installed"]] == ["keyboard", "touch"]
        print("STATS health_after", json.dumps(after), flush=True)
        result["companion"] = after
    print("RESULT " + json.dumps(result))

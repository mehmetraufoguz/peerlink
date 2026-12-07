#!/usr/bin/env python3
"""CLI onboarding test: pairing codes, the setup wizard, the skill command and package-manager detection.
Runs on macOS, Linux and Windows (the interactive wizard check needs a pty, so it is skipped on Windows).

Everything happens under a temporary HOME (HOME / USERPROFILE), so ~/.config/peerlink, ~/.claude and a running relay are
not touched. PEERLINK_NO_SERVICE=1 hides launchd/systemd from the relay, because the service label is global (not per-HOME)
and a `down` or `restart` would otherwise stop the real service. The wizard runs with --no-start, except one case that
starts a loopback-only relay inside the temporary HOME.

Usage: python3 scripts/cli_test.py        (exit code 0 = all passed)
"""
import argparse, contextlib, io, json, os, re, shutil, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.environ.get("PEERLINK_REPO") or os.path.dirname(HERE)
sys.path.insert(0, REPO)
from peerlink import relay  # noqa: E402

results = []


def check(name, cond, detail=""):
    results.append(bool(cond))
    print(("PASS  " if cond else "FAIL  ") + name + ("" if cond else f"   {detail}"))


def run(home, *args, stdin=None, extra_env=None):
    env = {**os.environ, "HOME": home, "USERPROFILE": home, "PYTHONIOENCODING": "utf-8"}
    for k in ("PEERLINK_SECRET", "PEERLINK_SESS_DIR", "PEERLINK_SOCK_DIR"): env.pop(k, None)
    env["PEERLINK_NO_SERVICE"] = "1"  # never touch the real launchd/systemd job (its label is global, not per-HOME)
    env.update(extra_env or {})
    return subprocess.run([sys.executable, "-m", "peerlink", *args], cwd=REPO, env=env, input=stdin,
                          capture_output=True, text=True, timeout=60)


def cfg_of(home):
    with open(os.path.join(home, ".config", "peerlink", "config.json"), encoding="utf-8") as f: return json.load(f)


def test_codes():
    codes = {relay.new_pairing_code() for _ in range(200)}
    shape = re.compile(r"[%s]{5}(-[%s]{5}){3}" % (relay.CODE_ALPHABET, relay.CODE_ALPHABET))
    check("generated pairing codes are 4x5 characters without look-alikes", all(shape.fullmatch(c) for c in codes))
    check("generated pairing codes are unique", len(codes) == 200)
    c = relay.new_pairing_code()
    flat = c.replace("-", "")
    check("a typed code is normalized (case, spaces, missing dashes)",
          relay.clean_code(c.upper()) == c and relay.clean_code(flat) == c and relay.clean_code(" ".join(c.split("-"))) == c)
    legacy = "a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718"
    check("an older long secret and a self-chosen passphrase are left alone",
          relay.clean_code(legacy) == legacy and relay.clean_code("My Own Passphrase 123") == "My Own Passphrase 123"
          and relay.clean_code("abc01-lilio-abcde-abcde") == "abc01-lilio-abcde-abcde")


def test_version(home):
    r = run(home, "--version")
    check("--version prints the version", r.returncode == 0 and r.stdout.strip() == f"peerlink {relay.__version__}", r.stdout + r.stderr)


def test_skill(home):
    dst = os.path.join(home, ".claude", "skills", "peerlink")
    r = run(home, "skill", "status")
    check("skill status: missing before install", "skill: missing" in r.stdout, r.stdout + r.stderr)
    r = run(home, "skill")
    check("skill install copies SKILL.md and its scripts",
          r.returncode == 0 and os.path.isfile(os.path.join(dst, "SKILL.md")) and os.path.isfile(os.path.join(dst, "scripts", "ensure.sh")),
          r.stdout + r.stderr)
    check("skill status: current after install", "skill: current" in run(home, "skill", "status").stdout)
    with open(os.path.join(dst, "SKILL.md"), "a", encoding="utf-8") as f: f.write("\nstale edit\n")
    check("skill status: outdated after the copy drifts", "skill: outdated" in run(home, "skill", "status").stdout)
    run(home, "skill")
    check("skill install refreshes an outdated copy", "skill: current" in run(home, "skill", "status").stdout)
    shutil.rmtree(dst)
    os.makedirs(dst)
    with open(os.path.join(dst, "SKILL.md"), "w", encoding="utf-8") as f: f.write("---\nname: something-else\n---\n")
    r = run(home, "skill")
    check("skill install refuses to overwrite someone else's skill", r.returncode != 0 and "not the peerlink skill" in (r.stdout + r.stderr), r.stdout + r.stderr)


def test_setup_flags(home):
    code = relay.new_pairing_code()
    r = run(home, "setup", "--no-start", "--label", "macA", "--secret", code, "--peer", "192.168.1.20")
    cfg = cfg_of(home) if r.returncode == 0 else {}
    check("setup with flags writes the config", cfg.get("label") == "macA" and cfg.get("secret") == code and cfg.get("peers") == ["192.168.1.20"],
          r.stdout + r.stderr)
    check("setup never prints a code that was passed in", code not in r.stdout + r.stderr)
    r = run(home, "setup", "--no-start", "--label", "bad name!", "--secret", code, "--peer", "1.2.3.4")
    check("setup rejects an invalid name", r.returncode != 0 and "name:" in (r.stdout + r.stderr), r.stdout + r.stderr)


def test_setup_start(home):
    """The whole non-interactive path with a real (loopback-only) relay in an isolated HOME: start, next steps, doctor, stop."""
    import socket
    with socket.socket() as sk:
        sk.bind(("127.0.0.1", 0)); port = sk.getsockname()[1]
    sess, socks = os.path.join(home, "sessions"), os.path.join(home, "socks")
    os.makedirs(sess); os.makedirs(socks, mode=0o700)
    env = {"PEERLINK_SESS_DIR": sess, "PEERLINK_SOCK_DIR": socks}
    os.makedirs(os.path.join(home, ".config", "peerlink"), exist_ok=True)
    with open(os.path.join(home, ".config", "peerlink", "config.json"), "w", encoding="utf-8") as f:
        json.dump({"bind": "127.0.0.1", "advertise": "127.0.0.1", "port": port, "interval": 2}, f)
    code = relay.new_pairing_code()
    try:
        r = run(home, "setup", "--label", "selfA", "--secret", code, "--peer", f"127.0.0.1:{port}", extra_env=env)
        out = r.stdout + r.stderr
        check("setup starts the relay and then lists the next steps for the other computer",
              "starting the relay" in out and "This computer: selfA (127.0.0.1)" in out and "peerlink setup" in out, out[-900:])
        # the relay peers with itself here, so doctor rightly objects to the duplicate name; only check that it ran and sees the relay
        check("setup runs doctor when peers were given", "peerlink doctor" in out and "relay UP: label=selfA" in out, out[-900:])
        check("setup does not print the code it was given", code not in out)
    finally:
        run(home, "down", extra_env=env)


def test_wizard(home):
    """Drive the real prompts through a pty: first computer (generate a code, skip the address), then another computer."""
    import pty, select, time

    def drive(answers):
        env = {**os.environ, "HOME": home, "USERPROFILE": home, "PYTHONIOENCODING": "utf-8", "PEERLINK_NO_SERVICE": "1"}
        for k in ("PEERLINK_SECRET", "PEERLINK_SESS_DIR", "PEERLINK_SOCK_DIR"): env.pop(k, None)
        pid, fd = pty.fork()
        if pid == 0:
            os.chdir(REPO)
            os.execve(sys.executable, [sys.executable, "-m", "peerlink", "setup", "--no-start"], env)
        out, sent, deadline = b"", 0, time.time() + 30
        while time.time() < deadline:
            r, _, _ = select.select([fd], [], [], 0.3)
            if r:
                try: chunk = os.read(fd, 4096)
                except OSError: break
                if not chunk: break
                out += chunk
            prompts = [b"press Enter for the suggestion", b"code: ", b"address"]
            # answer each prompt once, in order, when its prompt text has appeared after the previous answer
            if sent < len(answers) and out.endswith((b": ", b"]: ")) and prompts[sent] in out:
                time.sleep(0.1); os.write(fd, answers[sent].encode() + b"\n"); sent += 1
                out += b"\n"
        try:
            if time.time() >= deadline: os.kill(pid, 9)  # stuck on a prompt we didn't expect
            os.waitpid(pid, 0)
        except (ChildProcessError, ProcessLookupError): pass
        return re.sub(rb"\x1b\[[0-9;?]*[A-Za-z]", b"", out).decode("utf-8", "replace").replace("\r", "")

    with contextlib.suppress(FileNotFoundError): os.remove(os.path.join(home, ".config", "peerlink", "config.json"))  # start unpaired
    out = drive(["", "", ""])
    cfg = cfg_of(home)
    shown = re.search(r"new pairing code: (\S+)", out)
    code = shown.group(1) if shown else None
    check("wizard (first computer): Enter, Enter, Enter makes a name, a code and no peers",
          shown and cfg.get("secret") == code and cfg.get("peers") == [] and cfg.get("label") == relay.HOSTNAME, out[-600:])
    check("wizard explains where to find the other computer's address", "ipconfig" in out and "skip" in out.lower(), out[-600:])

    os.remove(os.path.join(home, ".config", "peerlink", "config.json"))
    out = drive(["winB", code.upper().replace("-", ""), "192.168.1.10"])
    cfg = cfg_of(home)
    check("wizard (other computer): a pasted code is normalized and the address is stored",
          cfg.get("label") == "winB" and cfg.get("secret") == code and cfg.get("peers") == ["192.168.1.10"], out[-600:])
    check("wizard does not echo a code the user typed", code.replace("-", "") not in out.lower().replace("-", "").replace(" ", "") or "new pairing code" in out)


def test_next_steps():
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        relay.print_next_steps("macA", "192.168.1.10", "abcde-fghjk-mnpqr-stuvw", [])
    first = buf.getvalue()
    check("next steps (first computer) show the code, this address and the peer add hint",
          "abcde-fghjk-mnpqr-stuvw" in first and "192.168.1.10" in first and "peerlink peer add" in first, first)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        relay.print_next_steps("winB", "192.168.1.20", None, ["192.168.1.10"])
    second = buf.getvalue()
    check("next steps on the second computer: just the last step, with its own address",
          "peerlink peer add 192.168.1.20" in second and "install peerlink" not in second, second)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        relay.print_next_steps("macA", "192.168.1.10", None, [])
    reuse = buf.getvalue()
    check("next steps with a reused code say 'the same one' instead of printing it", "the same one you used here" in reuse and "abcde" not in reuse, reuse)


def test_package_manager():
    old = relay.REPO_DIR
    try:
        for path, want in (("/opt/homebrew/Cellar/peerlink/0.9.0/libexec", "homebrew"),
                           ("/home/linuxbrew/.linuxbrew/Cellar/peerlink/0.9.0/libexec", "homebrew"),
                           ("C:\\Users\\me\\scoop\\apps\\peerlink\\0.9.0", "scoop"),
                           ("/Users/me/.peerlink", None), ("/Users/me/Documents/GitHub/peerlink", None)):
            relay.REPO_DIR = path
            check(f"package manager detected for {path}", relay.package_manager() == want, relay.package_manager())
        relay.REPO_DIR = "/opt/homebrew/Cellar/peerlink/0.9.0/libexec"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            relay.cmd_update(argparse.Namespace(port=None, secret=None, peer=[], config=None), {})
        out = buf.getvalue()
        check("update under Homebrew points at brew upgrade (and does not git pull)", "brew upgrade peerlink" in out and "peerlink skill" in out, out)
    finally:
        relay.REPO_DIR = old


def main():
    home = tempfile.mkdtemp(prefix="peerlink-cli-")
    try:
        test_codes(); test_next_steps(); test_package_manager()
        test_version(home); test_skill(home); test_setup_flags(home); test_setup_start(home)
        if os.name == "posix": test_wizard(home)
        else: print("SKIP  interactive wizard (needs a pty)")
    except Exception as e:
        results.append(False); print(f"FAIL  {type(e).__name__}: {e}")
    finally:
        shutil.rmtree(home, ignore_errors=True)
    print(f"\n{sum(results)}/{len(results)} passed")
    return 0 if results and all(results) else 1


if __name__ == "__main__":
    sys.exit(main())

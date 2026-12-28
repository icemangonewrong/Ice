import os, sys, subprocess, time, collections
os.environ["PATH"] = os.getcwd() + os.pathsep + os.environ["PATH"]
def child(mode):
    import faulthandler, threading, re
    fh = open(f"c-{mode}.txt", "w")
    os.dup2(fh.fileno(), 2)
    if mode == "ice":
        os.environ["ICEPLEX_LOGS"] = os.path.abspath("icelogs"); os.environ["PYTHONIOENCODING"] = "utf-8"
        from iceplex import log; log.setup()
        from iceplex.player import NO_SCRIPTS
        fh = log._crash_fh
    if "all" in mode: faulthandler.enable(file=fh, all_threads=True)
    elif "own" in mode: faulthandler.enable(file=fh, all_threads=False)
    import mpv
    def n():
        fh.flush(); return open(fh.name, errors="replace").read().count("e24c4a02")
    kw = NO_SCRIPTS if mode == "ice" else {}
    if "noscripts" in mode:
        kw = dict(load_scripts="no", load_stats_overlay="no", load_console="no", load_auto_profiles="no",
                  load_select="no", load_positioning="no", load_commands="no", load_context_menu="no")
    base = dict(vo="gpu-next,gpu,direct3d,null", ao="null", keep_open="yes", idle="yes", force_window="yes", osc="no", osd_level="0",
                input_default_bindings="no", input_vo_keyboard="no", input_cursor="yes", cursor_autohide="no", ytdl="no",
                terminal="no", loglevel="info", log_handler=lambda *a: print("  mpv", *[str(x).strip() for x in a], flush=True))
    m = mpv.MPV(**base, **kw)
    print("load options:", [o for o in m._get_property("options") if o.startswith("load-") or "script" in o], flush=True)
    def msg(*a): pass
    for k, w in (("MOUSE_MOVE", "move"), ("MBTN_LEFT", "click")):
        m.keybind(k, f"script-message ice-mouse {w}")
    m.register_message_handler("ice-mouse", msg)
    # A busy Python app, like the window thread: many frames coming and going.
    rx = re.compile(r"(a|b)+c", re.I)
    def busy():
        def deep(k): return rx.sub("x", "abab" * 3) if k == 0 else deep(k - 1)
        while True:
            for i in range(300): deep(i % 25)
            time.sleep(0.0005)
    for _ in range(3): threading.Thread(target=busy, daemon=True).start()
    time.sleep(2); print("after start", n(), flush=True)
    m.play("av://lavfi:testsrc2=size=1280x720:rate=60:duration=600"); time.sleep(4); print("playing", n(), flush=True)
    for i in range(6): m.pause = True; time.sleep(.3); m.pause = False; time.sleep(.3)
    print("pauses", n(), flush=True)
    for i in range(20):
        try: m.command("seek", str(5 + i * 3), "absolute+exact")
        except Exception as e: print("seek", e)
        time.sleep(.3)
    print("seeks", n(), flush=True)
    for i in range(300): m.command("script-message", "ice-mouse", "move"); time.sleep(.004)
    print("mouse", n(), flush=True)
    for i in range(8): m.play("av://lavfi:testsrc2=size=1280x720:rate=60:duration=600"); time.sleep(1); m.command("stop"); time.sleep(.3)
    print("channel changes", n(), flush=True)
    m.fullscreen = True; time.sleep(1); m.fullscreen = False; time.sleep(1); print("fullscreen", n(), flush=True)
    print("DONE", flush=True); m.terminate()
    if mode == "ice": log.clean_exit()
    os._exit(0)
def boom():
    os.environ["ICEPLEX_LOGS"] = os.path.abspath("icelogs")
    from iceplex import log; log.setup()
    if sys.argv[1] == "boom":
        import ctypes; ctypes.string_at(0)
    time.sleep(8); log.clean_exit(); os._exit(0)
if len(sys.argv) > 1: boom() if sys.argv[1] in ("boom", "after") else child(sys.argv[1])
else:
    res = collections.Counter()
    for i in range(25):
        p = subprocess.run([sys.executable, "crash_test.py", "ice"], capture_output=True, text=True, errors="replace", timeout=150, env=dict(os.environ, PYTHONIOENCODING="utf-8"))
        res[hex(p.returncode & 0xffffffff)] += 1
        lg = open("icelogs/ice.log", encoding="utf-8", errors="replace").read()
        print("ice", i, hex(p.returncode & 0xffffffff), "DONE" in lg + p.stdout, "seeks 0" in lg + p.stdout, "fullscreen 0" in lg + p.stdout, os.listdir("icelogs"), flush=True)
        if i == 0: print(lg[-2500:].encode("ascii", "replace").decode())
    print("#### ice", dict(res), flush=True)
    for x in ("boom", "after"): print(x, hex(subprocess.run([sys.executable, "crash_test.py", x]).returncode & 0xffffffff)); time.sleep(6)
    print("LOGTAIL", open("icelogs/ice.log", encoding="utf-8", errors="replace").read()[-1800:].encode("ascii", "replace").decode(), os.listdir("icelogs"))

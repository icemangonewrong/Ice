import os, sys, time
os.environ["PATH"] = os.getcwd() + os.pathsep + os.environ["PATH"]
os.environ["ICEPLEX_LOGS"] = os.path.abspath("icelogs")
from iceplex import log; log.setup()
from PySide6.QtWidgets import QApplication
from PySide6.QtCore import QTimer
app = QApplication([])
from iceplex.window import MainWindow
w = MainWindow(); w.show(); m = w.player.video.mpv
def opts(): log.info("scripts: " + str({k: m._get_property("options/" + k) for k in ("load-scripts", "load-console", "load-select", "load-commands", "load-stats-overlay", "load-context-menu")}))
QTimer.singleShot(3000, opts)
QTimer.singleShot(4000, lambda: m.play("av://lavfi:testsrc2=size=1280x720:rate=60:duration=600"))
for i in range(15): QTimer.singleShot(7000 + i * 300, lambda i=i: m.command("seek", str(5 + i * 3), "absolute+exact"))
QTimer.singleShot(12500, lambda: log.info(f"at {m.time_pos} on {m.current_vo}"))
QTimer.singleShot(13000, app.quit)
app.exec(); log.info("quit ok"); w.player.video.shutdown(); log.clean_exit()
print(open("icelogs/ice.log", encoding="utf-8").read().encode("ascii", "replace").decode(), os.listdir("icelogs"), flush=True); os._exit(0)

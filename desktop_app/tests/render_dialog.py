"""离屏渲染校准窗口和虚拟手环，存成 PNG 看布局：QT_QPA_PLATFORM=offscreen python3 desktop_app/tests/render_dialog.py <输出目录>"""
import sys
import time
from pathlib import Path

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))
OUT = Path(sys.argv[1])

from PySide6.QtWidgets import QApplication, QFrame, QLabel, QVBoxLayout, QWidget  # noqa: E402

app = QApplication([])

import app as main_app  # noqa: E402
from band_calibration_dialog import BandCalibrationDialog  # noqa: E402
from band_model import BandCalibration, BandSimulator  # noqa: E402


class FakeSerial:
    is_connected = True

    def __init__(self, sim):
        self.sim = sim
        self.sent = []

    def send_rgb(self, r, g, b, a=0, h=7, rel=2, fps_limit=14.0, force=False):
        self.sim.submit("C", (r, g, b, a, h, rel)); self.sent.append(("C", r, g, b)); return True

    def send_flash(self, r, g, b, a=0, h=2, rel=1):
        self.sim.submit("FLASH", (r, g, b, a, h, rel)); self.sent.append(("FLASH", r, g, b, h, rel)); return True

    def send_off(self):
        self.sim.submit("o"); self.sent.append(("o",)); return True

    def send_raw(self, line):
        self.sent.append(("raw", line)); return True


def wrap_card(title, inner):
    f = QFrame(); f.setObjectName("Card")
    lay = QVBoxLayout(f); lbl = QLabel(title); lbl.setObjectName("CardTitle")
    lay.addWidget(lbl); lay.addLayout(inner)
    return f


cal = BandCalibration()
sim = BandSimulator(cal)
ser = FakeSerial(sim)
parent = QWidget()
dlg = BandCalibrationDialog(parent, cal, sim, ser, main_app.WristbandPreviewWidget, wrap_card,
                            has_flash=lambda: True, request_ping=lambda: None)
dlg.resize(640, 640)
dlg.show()
app.processEvents()
dlg.grab().save(str(OUT / "cal_tab1.png"))

# 第 2 页：开始对照闪烁，等闪光到达预览的中段再截图
tabs = dlg.findChild(main_app.QTabWidget) if hasattr(main_app, "QTabWidget") else None
from PySide6.QtWidgets import QTabWidget  # noqa: E402
tabs = dlg.findChild(QTabWidget)
tabs.setCurrentIndex(1)
dlg.combo_test.setCurrentIndex(3)
dlg.btn_flash.setChecked(True)
t0 = time.monotonic()
while time.monotonic() - t0 < 0.55:
    app.processEvents(); time.sleep(0.005)
dlg.grab().save(str(OUT / "cal_tab2.png"))
print("sent:", ser.sent[:6])
print("preview rgb during flash:", dlg.preview._rgb)
dlg.reject()
print("rendered ok")

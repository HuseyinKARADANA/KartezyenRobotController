import sys
import threading
import time
from typing import Optional, List, Tuple, Dict
import re

from PyQt6.QtCore import Qt, QThread, pyqtSignal, QObject, QRectF
from PyQt6.QtWidgets import (
    QApplication,
    QMainWindow,
    QWidget,
    QFileDialog,
    QVBoxLayout,
    QHBoxLayout,
    QPushButton,
    QLabel,
    QLineEdit,
    QComboBox,
    QPlainTextEdit,
    QProgressBar,
    QGroupBox,
    QMessageBox,
    QSpinBox,
    QGraphicsView,
    QGraphicsScene,
    QDoubleSpinBox,
)
from PyQt6.QtGui import QPen, QColor

import serial
import serial.tools.list_ports


class SerialWorker(QThread):
    line_received = pyqtSignal(str)
    error = pyqtSignal(str)

    def __init__(self, ser: serial.Serial):
        super().__init__()
        self._ser = ser
        self._running = True

    def run(self) -> None:
        try:
            while self._running and self._ser and self._ser.is_open:
                if self._ser.in_waiting:
                    try:
                        line = self._ser.readline().decode(errors="ignore").strip()
                        if line:
                            self.line_received.emit(line)
                    except Exception as exc:  # noqa: BLE001
                        self.error.emit(f"Seri okuma hatasi: {exc}")
                        time.sleep(0.02)
                else:
                    time.sleep(0.01)
        except Exception as exc:  # noqa: BLE001
            self.error.emit(f"Seri izleme hatasi: {exc}")

    def stop(self) -> None:
        self._running = False


class SerialManager(QObject):
    message = pyqtSignal(str)
    error = pyqtSignal(str)
    connected = pyqtSignal()
    disconnected = pyqtSignal()

    def __init__(self) -> None:
        super().__init__()
        self._ser: Optional[serial.Serial] = None
        self._reader: Optional[SerialWorker] = None

    def list_ports(self) -> List[str]:
        return [p.device for p in serial.tools.list_ports.comports()]

    def connect(self, port: str, baud: int) -> bool:
        try:
            self.disconnect()
            self._ser = serial.Serial(port=port, baudrate=baud, timeout=0.1)
            self._reader = SerialWorker(self._ser)
            self._reader.line_received.connect(self.message.emit)
            self._reader.error.connect(self.error.emit)
            self._reader.start()
            self.connected.emit()
            return True
        except Exception as exc:  # noqa: BLE001
            self.error.emit(f"Baglanti hatasi: {exc}")
            self.disconnect()
            return False

    def disconnect(self) -> None:
        try:
            if self._reader and self._reader.isRunning():
                self._reader.stop()
                self._reader.wait(500)
        finally:
            self._reader = None
            if self._ser:
                try:
                    if self._ser.is_open:
                        self._ser.close()
                finally:
                    self._ser = None
            self.disconnected.emit()

    def is_connected(self) -> bool:
        return bool(self._ser and self._ser.is_open)

    def write_line(self, text: str) -> None:
        if not self.is_connected():
            self.error.emit("Seri baglanti yok")
            return
        try:
            payload = (text.strip() + "\n").encode()
            self._ser.write(payload)
        except Exception as exc:  # noqa: BLE001
            self.error.emit(f"Yazma hatasi: {exc}")


class GCodeStreamer(QThread):
    progress = pyqtSignal(int)  # 0..100
    sent = pyqtSignal(str)
    finished_ok = pyqtSignal()
    failed = pyqtSignal(str)

    def __init__(self, serial_manager: SerialManager, lines: List[str], line_delay_ms: int = 10) -> None:
        super().__init__()
        self._sm = serial_manager
        self._lines = [l.strip() for l in lines if l.strip() and not l.strip().startswith(";")]
        self._line_delay_ms = max(0, line_delay_ms)
        self._pause = threading.Event()
        self._pause.set()  # not paused
        self._stop = False

    def run(self) -> None:
        total = len(self._lines)
        if total == 0:
            self.failed.emit("G-code dosyasi bos")
            return
        try:
            for idx, line in enumerate(self._lines, start=1):
                if self._stop:
                    break
                self._pause.wait()  # block if paused
                self._sm.write_line(line)
                self.sent.emit(line)
                if self._line_delay_ms:
                    time.sleep(self._line_delay_ms / 1000.0)
                percent = int(idx * 100 / total)
                self.progress.emit(percent)
            if not self._stop:
                self.progress.emit(100)
                self.finished_ok.emit()
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc))

    def pause(self) -> None:
        self._pause.clear()

    def resume(self) -> None:
        self._pause.set()

    def stop(self) -> None:
        self._stop = True
        self._pause.set()


class MacroRunner(QThread):
    sent = pyqtSignal(str)
    finished_ok = pyqtSignal()
    failed = pyqtSignal(str)

    def __init__(self, serial_manager: SerialManager, counts: Dict[str, int], parallel: bool, delay_ms: int) -> None:
        super().__init__()
        self._sm = serial_manager
        self._counts = {k: max(0, int(v)) for k, v in counts.items()}
        self._parallel = parallel
        self._delay_ms = max(0, int(delay_ms))
        self._stop = False
        self._ok_event = threading.Event()
        self._last_err: Optional[str] = None
        self._sm.message.connect(self._on_msg)

    def _on_msg(self, txt: str) -> None:
        t = txt.strip().lower()
        if t.startswith("err"):
            self._last_err = txt
        if t == "ok" or t.endswith(" ok"):
            self._ok_event.set()

    def stop(self) -> None:
        self._stop = True

    def _send_and_wait_ok(self, token: str, timeout_s: float = 3.0) -> bool:
        self._ok_event.clear()
        self._last_err = None
        self._sm.write_line(token)
        self.sent.emit(token)
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            if self._stop:
                return False
            if self._ok_event.is_set():
                return True
            time.sleep(0.01)
        return True  # fallback: proceed even if no ok (avoid deadlock)

    def run(self) -> None:
        try:
            tokens_order = ["X+", "X-", "Y+", "Y-", "Z+", "Z-"]
            remaining = dict(self._counts)
            if self._parallel:
                while not self._stop and any(v > 0 for v in remaining.values()):
                    for t in tokens_order:
                        if self._stop:
                            break
                        if remaining.get(t, 0) > 0:
                            self._send_and_wait_ok(t)
                            remaining[t] -= 1
                            if self._delay_ms:
                                time.sleep(self._delay_ms / 1000.0)
                self.finished_ok.emit()
            else:
                for t in tokens_order:
                    cnt = remaining.get(t, 0)
                    for _ in range(cnt):
                        if self._stop:
                            self.finished_ok.emit()
                            return
                        self._send_and_wait_ok(t)
                        if self._delay_ms:
                            time.sleep(self._delay_ms / 1000.0)
                self.finished_ok.emit()
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc))


class StepsFileRunner(QThread):
    sent = pyqtSignal(str)
    finished_ok = pyqtSignal()
    failed = pyqtSignal(str)

    def __init__(self, serial_manager: SerialManager, text: str, delay_ms: int) -> None:
        super().__init__()
        self._sm = serial_manager
        self._program = self._parse(text)  # List[List[str]] lines -> tokens
        self._delay_ms = max(0, int(delay_ms))
        self._stop = False
        self._ok_event = threading.Event()
        self._done_event = threading.Event()
        self._last_err: Optional[str] = None
        self._sm.message.connect(self._on_msg)

    def _on_msg(self, txt: str) -> None:
        t = txt.strip().lower()
        if t.startswith("err"):
            self._last_err = txt
        if t == "ok" or t.endswith(" ok"):
            self._ok_event.set()
        if t == "done" or t.endswith(" done"):
            self._done_event.set()

    def stop(self) -> None:
        self._stop = True

    def _parse_line(self, line: str) -> List[str]:
        cmds: List[str] = []
        w = line.strip()
        if not w:
            return cmds
        wl = w.lower()
        # pass-through setup lines (speed/accel/step/enable/scurve/soft)
        if wl.startswith("speed ") or wl.startswith("accel ") or wl.startswith("step ") or wl.startswith("enable ") or wl.startswith("scurve ") or wl.startswith("soft "):
            cmds.append("RAW:" + w.upper())
            return cmds
        # strip leading 'adimN'
        if wl.startswith("adim") or wl.startswith("adım"):
            parts = wl.split(None, 1)
            w = parts[1] if len(parts) > 1 else ""
            if not w:
                return cmds
            wl = w
        words = wl.replace(',', ' ').split()
        i = 0
        while i < len(words):
            tok = words[i]
            if 'bekle' in tok or 'sn' in tok:
                m = re.search(r"(\d+)", tok)
                if not m and i + 1 < len(words):
                    m = re.search(r"(\d+)", words[i + 1])
                    if m:
                        i += 1
                sec = int(m.group(1)) if m else 0
                cmds.append(f"WAIT:{sec}")
                i += 1
                continue
            if tok == 'gripper':
                mode = None
                count = 1
                if i + 1 < len(words):
                    nxt = words[i + 1]
                    if nxt in ('aç', 'ac', 'kapat'):
                        mode = nxt; i += 1
                if i + 1 < len(words):
                    m = re.match(r"(\d+)", words[i + 1])
                    if m:
                        count = int(m.group(1)); i += 1
                token = 'GOPEN' if mode in ('aç', 'ac') else 'GCLOSE'
                cmds.extend([token] * count)
                i += 1
                continue
            m = re.match(r"^(\d+)\s*([xyz])$", tok)
            if m:
                n = int(m.group(1)); axis = m.group(2).upper()
                cmds.extend([f"{axis}+"] * n)
                i += 1
                continue
            m = re.match(r"^(\d+)\s*-\s*([xyz])$", tok)
            if m:
                n = int(m.group(1)); axis = m.group(2).upper()
                cmds.extend([f"{axis}-"] * n)
                i += 1
                continue
            m = re.match(r"^[xyz](\d+)-[xyz]$", tok)
            if m:
                n = int(m.group(1))
                axis = tok[-1].upper()
                cmds.extend([f"{axis}-"] * n)
                i += 1
                continue
            i += 1
        return cmds

    def _parse(self, text: str) -> List[List[str]]:
        program: List[List[str]] = []
        for raw in text.splitlines():
            s = raw.strip()
            if not s:
                continue
            cmds = self._parse_line(s)
            if cmds:
                program.append(cmds)
        return program

    def _send_and_wait_ok(self, token: str, timeout_s: float = 3.0) -> bool:
        self._ok_event.clear()
        self._last_err = None
        to_send = token
        if token.startswith("RAW:"):
            to_send = token[4:]
        self._sm.write_line(to_send)
        self.sent.emit(to_send)
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            if self._stop:
                return False
            if self._ok_event.is_set():
                return True
            time.sleep(0.01)
        return True

    def _sync_and_wait_done(self, timeout_s: float = 120.0) -> bool:
        self._done_event.clear()
        self._sm.write_line("SYNC")
        self.sent.emit("SYNC")
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            if self._stop:
                return False
            if self._done_event.is_set():
                return True
            time.sleep(0.02)
        return False

    def run(self) -> None:
        try:
            for line_cmds in self._program:
                if self._stop:
                    break
                # send tokens of this line; for RAW/setup wait ok, for moves fire-and-forget; SYNC at end
                for token in line_cmds:
                    if self._stop:
                        break
                    if token.startswith('WAIT:'):
                        self._sync_and_wait_done()
                        sec = int(token.split(':', 1)[1])
                        time.sleep(sec)
                        continue
                    if token.startswith('RAW:'):
                        self._send_and_wait_ok(token)
                    else:
                        self._ok_event.clear()
                        self._sm.write_line(token)
                        self.sent.emit(token)
                    if self._delay_ms:
                        time.sleep(self._delay_ms / 1000.0)
                if self._stop:
                    break
                self._sync_and_wait_done()
            self.finished_ok.emit()
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc))


class ToolpathView(QGraphicsView):
    def __init__(self) -> None:
        super().__init__()
        self.setRenderHints(self.renderHints())
        self._scene = QGraphicsScene()
        self.setScene(self._scene)
        self.setBackgroundBrush(QColor(30, 30, 30))
        self._pen_move = QPen(QColor(80, 200, 120))  # cut/feed
        self._pen_rapid = QPen(QColor(200, 200, 80))  # rapid
        self._pen_travel = QPen(QColor(120, 120, 120))  # travel (if used)
        for p in (self._pen_move, self._pen_rapid, self._pen_travel):
            p.setWidthF(0.0)

    def clear(self) -> None:
        self._scene.clear()

    def draw_paths(self, segments: List[Tuple[Tuple[float, float], Tuple[float, float], str]]) -> None:
        self._scene.clear()
        if not segments:
            return
        minx = min(min(a[0] for a, b, m in segments), min(b[0] for a, b, m in segments))
        maxx = max(max(a[0] for a, b, m in segments), max(b[0] for a, b, m in segments))
        miny = min(min(a[1] for a, b, m in segments), min(b[1] for a, b, m in segments))
        maxy = max(max(a[1] for a, b, m in segments), max(b[1] for a, b, m in segments))
        self._scene.addRect(QRectF(minx, miny, maxx - minx if maxx>minx else 1, maxy - miny if maxy>miny else 1), QPen(QColor(80,80,80)))
        for (x0, y0), (x1, y1), mode in segments:
            pen = self._pen_move if mode == "cut" else self._pen_rapid
            self._scene.addLine(x0, -y0, x1, -y1, pen)
        self.fit_in_view()

    def fit_in_view(self) -> None:
        if self.scene() and not self.scene().items():
            return
        self.setSceneRect(self.scene().itemsBoundingRect())
        self.fitInView(self.sceneRect(), Qt.AspectRatioMode.KeepAspectRatio)


def parse_gcode_2d(lines: List[str]) -> List[Tuple[Tuple[float, float], Tuple[float, float], str]]:
    segments: List[Tuple[Tuple[float, float], Tuple[float, float], str]] = []
    x = 0.0
    y = 0.0
    absolute = True
    last_mode = "rapid"
    for raw in lines:
        s = raw.strip()
        if not s or s.startswith(";") or s.startswith("("):
            continue
        s_up = s.upper()
        if "G90" in s_up:
            absolute = True
            continue
        if "G91" in s_up:
            absolute = False
            continue
        is_g0 = s_up.startswith("G0") or " G0" in s_up
        is_g1 = s_up.startswith("G1") or " G1" in s_up
        if not (is_g0 or is_g1):
            continue
        nx = None
        ny = None
        for tok in s_up.split():
            if tok.startswith("X"):
                try:
                    nx = float(tok[1:])
                except Exception:
                    pass
            elif tok.startswith("Y"):
                try:
                    ny = float(tok[1:])
                except Exception:
                    pass
        tx = x
        ty = y
        if nx is not None:
            tx = (x + nx) if not absolute else nx
        if ny is not None:
            ty = (y + ny) if not absolute else ny
        if tx != x or ty != y:
            mode = "rapid" if is_g0 else "cut"
            segments.append(((x, y), (tx, ty), mode))
            x, y = tx, ty
            last_mode = mode
    return segments


def parse_steps_text_to_segments(text: str, mm_per_token: float = 1.0) -> List[Tuple[Tuple[float, float], Tuple[float, float], str]]:
    # Build 2D segments from steps file: per line accumulate net dx/dy, draw one segment
    segments: List[Tuple[Tuple[float, float], Tuple[float, float], str]] = []
    x = 0.0
    y = 0.0
    for raw in text.splitlines():
        s = raw.strip().lower()
        if not s:
            continue
        # drop leading adimN
        if s.startswith("adim") or s.startswith("adım"):
            parts = s.split(None, 1)
            s = parts[1] if len(parts) > 1 else ""
            if not s:
                continue
        # pass-through settings ignored for preview
        if s.startswith("speed ") or s.startswith("accel ") or s.startswith("step ") or s.startswith("enable ") or s.startswith("scurve ") or s.startswith("soft "):
            continue
        if "bekle" in s:
            # wait does not change position
            continue
        # line aggregate
        dx = 0.0
        dy = 0.0
        # matches like '8x', '7y', '4z', '7-z', '12-x', '37-x', '2-y', 'z14-z'
        for m in re.finditer(r"(\d+)\s*([xyz])", s):
            n = int(m.group(1)); axis = m.group(2)
            if axis == 'x': dx += n * mm_per_token
            elif axis == 'y': dy += n * mm_per_token
            # z ignored in 2D preview
        for m in re.finditer(r"(\d+)\s*-\s*([xyz])", s):
            n = int(m.group(1)); axis = m.group(2)
            if axis == 'x': dx -= n * mm_per_token
            elif axis == 'y': dy -= n * mm_per_token
        for m in re.finditer(r"([xyz])\s*(\d+)\s*-\s*([xyz])", s):
            n = int(m.group(2)); axis2 = m.group(3)
            if axis2 == 'x': dx -= n * mm_per_token
            elif axis2 == 'y': dy -= n * mm_per_token
        # gripper cmds ignored for preview
        if dx != 0.0 or dy != 0.0:
            x2 = x + dx
            y2 = y + dy
            segments.append(((x, y), (x2, y2), "cut"))
            x, y = x2, y2
    return segments


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("CNC GCODE Uploader")
        self.resize(1200, 980)

        self.serial_manager = SerialManager()
        self.streamer: Optional[GCodeStreamer] = None
        self.macro_runner: Optional[MacroRunner] = None
        self.steps_runner: Optional[StepsFileRunner] = None

        central = QWidget()
        self.setCentralWidget(central)

        root = QHBoxLayout(central)
        left = QVBoxLayout()
        right = QVBoxLayout()
        root.addLayout(left, 2)
        root.addLayout(right, 3)

        # Serial controls
        serial_group = QGroupBox("Seri Baglanti")
        sg = QHBoxLayout(serial_group)
        self.port_box = QComboBox()
        self.refresh_ports()
        self.baud_box = QComboBox()
        self.baud_box.addItems(["115200", "250000", "57600", "9600"]) 
        self.baud_box.setCurrentText("115200")
        self.btn_refresh = QPushButton("Yenile")
        self.btn_connect = QPushButton("Baglan")
        self.btn_disconnect = QPushButton("Ayir")
        sg.addWidget(QLabel("Port:"))
        sg.addWidget(self.port_box)
        sg.addWidget(QLabel("Baud:"))
        sg.addWidget(self.baud_box)
        sg.addWidget(self.btn_refresh)
        sg.addWidget(self.btn_connect)
        sg.addWidget(self.btn_disconnect)
        left.addWidget(serial_group)

        # File load and stream controls
        file_group = QGroupBox("G-code")
        fg = QVBoxLayout(file_group)
        row = QHBoxLayout()
        self.path_edit = QLineEdit()
        self.btn_browse = QPushButton("Dosya Sec")
        row.addWidget(self.path_edit)
        row.addWidget(self.btn_browse)
        fg.addLayout(row)

        row2 = QHBoxLayout()
        self.btn_start = QPushButton("Baslat")
        self.btn_pause = QPushButton("Duraklat")
        self.btn_resume = QPushButton("Devam")
        self.btn_stop = QPushButton("Durdur")
        self.delay_spin = QSpinBox()
        self.delay_spin.setRange(0, 2000)
        self.delay_spin.setValue(10)
        row2.addWidget(QLabel("Satir Gecikmesi (ms):"))
        row2.addWidget(self.delay_spin)
        row2.addStretch(1)
        row2.addWidget(self.btn_start)
        row2.addWidget(self.btn_pause)
        row2.addWidget(self.btn_resume)
        row2.addWidget(self.btn_stop)
        fg.addLayout(row2)

        self.progress = QProgressBar()
        fg.addWidget(self.progress)

        self.gcode_view = QPlainTextEdit()
        self.gcode_view.setReadOnly(True)
        fg.addWidget(self.gcode_view, 1)

        left.addWidget(file_group, 1)

        # Macro group for automatic jog sequences
        macro_group = QGroupBox("Otomatik Jog (Adim Komutlari)")
        mg = QVBoxLayout(macro_group)
        rowm1 = QHBoxLayout()
        self.spin_xp = QSpinBox(); self.spin_xp.setRange(0, 10000); self.spin_xp.setValue(0)
        self.spin_xm = QSpinBox(); self.spin_xm.setRange(0, 10000); self.spin_xm.setValue(0)
        self.spin_yp = QSpinBox(); self.spin_yp.setRange(0, 10000); self.spin_yp.setValue(0)
        self.spin_ym = QSpinBox(); self.spin_ym.setRange(0, 10000); self.spin_ym.setValue(0)
        self.spin_zp = QSpinBox(); self.spin_zp.setRange(0, 10000); self.spin_zp.setValue(0)
        self.spin_zm = QSpinBox(); self.spin_zm.setRange(0, 10000); self.spin_zm.setValue(0)
        rowm1.addWidget(QLabel("X+")); rowm1.addWidget(self.spin_xp)
        rowm1.addWidget(QLabel("X-")); rowm1.addWidget(self.spin_xm)
        rowm1.addWidget(QLabel("Y+")); rowm1.addWidget(self.spin_yp)
        rowm1.addWidget(QLabel("Y-")); rowm1.addWidget(self.spin_ym)
        rowm1.addWidget(QLabel("Z+")); rowm1.addWidget(self.spin_zp)
        rowm1.addWidget(QLabel("Z-")); rowm1.addWidget(self.spin_zm)
        mg.addLayout(rowm1)
        rowm2 = QHBoxLayout()
        self.macro_delay = QSpinBox(); self.macro_delay.setRange(0, 2000); self.macro_delay.setValue(10)
        self.btn_macro_seq = QPushButton("Sirali Gonder")
        self.btn_macro_par = QPushButton("Beraber Gonder")
        self.btn_macro_stop = QPushButton("Makroyu Durdur")
        rowm2.addWidget(QLabel("Aralik (ms):")); rowm2.addWidget(self.macro_delay)
        rowm2.addStretch(1)
        rowm2.addWidget(self.btn_macro_seq)
        rowm2.addWidget(self.btn_macro_par)
        rowm2.addWidget(self.btn_macro_stop)
        mg.addLayout(rowm2)
        left.addWidget(macro_group)

        # Steps file group
        steps_group = QGroupBox("Adimlar.txt Calistirici")
        sg2 = QVBoxLayout(steps_group)
        r1 = QHBoxLayout()
        self.steps_path = QLineEdit()
        self.btn_steps_browse = QPushButton("Dosya Sec")
        r1.addWidget(self.steps_path)
        r1.addWidget(self.btn_steps_browse)
        sg2.addLayout(r1)
        r2 = QHBoxLayout()
        self.steps_delay = QSpinBox(); self.steps_delay.setRange(0, 2000); self.steps_delay.setValue(10)
        self.btn_steps_start = QPushButton("Baslat")
        self.btn_steps_stop = QPushButton("Durdur")
        r2.addWidget(QLabel("Komut Araligi (ms):")); r2.addWidget(self.steps_delay)
        r2.addStretch(1)
        r2.addWidget(self.btn_steps_start)
        r2.addWidget(self.btn_steps_stop)
        sg2.addLayout(r2)
        r3 = QHBoxLayout()
        self.steps_mm = QDoubleSpinBox(); self.steps_mm.setRange(0.01, 1000.0); self.steps_mm.setDecimals(2); self.steps_mm.setSingleStep(0.1); self.steps_mm.setValue(1.0)
        self.btn_steps_preview = QPushButton("Adimlari Onizle")
        r3.addWidget(QLabel("Onizleme mm/token:")); r3.addWidget(self.steps_mm)
        r3.addStretch(1)
        r3.addWidget(self.btn_steps_preview)
        sg2.addLayout(r3)
        left.addWidget(steps_group)

        # Preview group on right top
        preview_group = QGroupBox("Onizleme")
        pv = QVBoxLayout(preview_group)
        self.toolview = ToolpathView()
        self.btn_fit = QPushButton("Sigdir")
        pv.addWidget(self.toolview, 1)
        pv.addWidget(self.btn_fit)
        right.addWidget(preview_group, 3)

        # Manual jog controls
        jog_group = QGroupBox("Manuel Kontroller")
        jg = QVBoxLayout(jog_group)
        grid = QHBoxLayout()
        self.btn_x_minus = QPushButton("X-")
        self.btn_x_plus = QPushButton("X+")
        self.btn_y_minus = QPushButton("Y-")
        self.btn_y_plus = QPushButton("Y+")
        self.btn_z_minus = QPushButton("Z-")
        self.btn_z_plus = QPushButton("Z+")
        self.btn_grip_open = QPushButton("Gripper Ac")
        self.btn_grip_close = QPushButton("Gripper Kapat")
        for b in [self.btn_x_minus, self.btn_x_plus, self.btn_y_minus, self.btn_y_plus, self.btn_z_minus, self.btn_z_plus, self.btn_grip_open, self.btn_grip_close]:
            b.setAutoRepeat(True)
            b.setAutoRepeatDelay(200)
            b.setAutoRepeatInterval(100)
        grid.addWidget(self.btn_x_minus)
        grid.addWidget(self.btn_x_plus)
        grid.addWidget(self.btn_y_minus)
        grid.addWidget(self.btn_y_plus)
        grid.addWidget(self.btn_z_minus)
        grid.addWidget(self.btn_z_plus)
        grid.addWidget(self.btn_grip_open)
        grid.addWidget(self.btn_grip_close)
        jg.addLayout(grid)

        self.console = QPlainTextEdit()
        self.console.setReadOnly(True)
        jg.addWidget(QLabel("Konsol (Arduino Mesajlari)"))
        jg.addWidget(self.console, 1)

        right.addWidget(jog_group, 2)

        # Signals
        self.btn_refresh.clicked.connect(self.refresh_ports)
        self.btn_connect.clicked.connect(self.on_connect)
        self.btn_disconnect.clicked.connect(self.on_disconnect)
        self.btn_browse.clicked.connect(self.on_browse)
        self.btn_start.clicked.connect(self.on_start)
        self.btn_pause.clicked.connect(self.on_pause)
        self.btn_resume.clicked.connect(self.on_resume)
        self.btn_stop.clicked.connect(self.on_stop)
        self.btn_fit.clicked.connect(self.toolview.fit_in_view)
        self.btn_macro_seq.clicked.connect(lambda: self.start_macro(False))
        self.btn_macro_par.clicked.connect(lambda: self.start_macro(True))
        self.btn_macro_stop.clicked.connect(self.stop_macro)
        self.btn_steps_browse.clicked.connect(self.on_steps_browse)
        self.btn_steps_start.clicked.connect(self.on_steps_start)
        self.btn_steps_stop.clicked.connect(self.on_steps_stop)
        self.btn_steps_preview.clicked.connect(self.on_steps_preview)

        self.serial_manager.message.connect(self.on_serial_message)
        self.serial_manager.error.connect(self.on_serial_error)
        self.serial_manager.connected.connect(lambda: self.append_console("[INFO] Baglandi"))
        self.serial_manager.disconnected.connect(lambda: self.append_console("[INFO] Ayirildi"))

        self.btn_x_minus.pressed.connect(lambda: self.send_manual("X-"))
        self.btn_x_plus.pressed.connect(lambda: self.send_manual("X+"))
        self.btn_y_minus.pressed.connect(lambda: self.send_manual("Y-"))
        self.btn_y_plus.pressed.connect(lambda: self.send_manual("Y+"))
        self.btn_z_minus.pressed.connect(lambda: self.send_manual("Z-"))
        self.btn_z_plus.pressed.connect(lambda: self.send_manual("Z+"))
        self.btn_grip_open.pressed.connect(lambda: self.send_manual("GOPEN"))
        self.btn_grip_close.pressed.connect(lambda: self.send_manual("GCLOSE"))

    # UI helpers
    def refresh_ports(self) -> None:
        ports = self.serial_manager.list_ports()
        self.port_box.clear()
        self.port_box.addItems(ports)

    def append_console(self, text: str) -> None:
        self.console.appendPlainText(text)
        self.console.verticalScrollBar().setValue(self.console.verticalScrollBar().maximum())

    def on_serial_message(self, text: str) -> None:
        self.append_console(f"< {text}")

    def on_serial_error(self, text: str) -> None:
        self.append_console(f"[HATA] {text}")

    # Serial
    def on_connect(self) -> None:
        port = self.port_box.currentText()
        if not port:
            QMessageBox.warning(self, "Uyari", "Lutfen bir port secin")
            return
        baud = int(self.baud_box.currentText() or "115200")
        ok = self.serial_manager.connect(port, baud)
        if ok:
            self.append_console(f"[INFO] {port} @ {baud}")

    def on_disconnect(self) -> None:
        self.serial_manager.disconnect()

    # File I/O
    def on_browse(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "G-code dosyasi sec", "", "G-code Files (*.nc *.gcode *.txt);;All Files (*.*)")
        if path:
            self.path_edit.setText(path)
            try:
                with open(path, "r", encoding="utf-8", errors="ignore") as f:
                    content = f.read()
                self.gcode_view.setPlainText(content)
                self.update_preview()
            except Exception as exc:  # noqa: BLE001
                QMessageBox.critical(self, "Hata", f"Dosya okunamadi: {exc}")

    def update_preview(self) -> None:
        raw_lines = self.gcode_view.toPlainText().splitlines()
        segments = parse_gcode_2d(raw_lines)
        self.toolview.draw_paths(segments)

    # Streaming
    def on_start(self) -> None:
        if self.streamer and self.streamer.isRunning():
            QMessageBox.information(self, "Bilgi", "Akis zaten suruyor")
            return
        if not self.serial_manager.is_connected():
            QMessageBox.warning(self, "Uyari", "Once seri baglanin")
            return
        raw = self.gcode_view.toPlainText().splitlines()
        delay_ms = int(self.delay_spin.value())
        self.streamer = GCodeStreamer(self.serial_manager, raw, delay_ms)
        self.streamer.progress.connect(self.progress.setValue)
        self.streamer.sent.connect(lambda l: self.append_console(f"> {l}"))
        self.streamer.finished_ok.connect(lambda: self.append_console("[INFO] G-code tamamlandi"))
        self.streamer.failed.connect(lambda e: self.append_console(f"[HATA] {e}"))
        self.streamer.start()

    def on_pause(self) -> None:
        if self.streamer:
            self.streamer.pause()
            self.append_console("[INFO] Duraklatildi")

    def on_resume(self) -> None:
        if self.streamer:
            self.streamer.resume()
            self.append_console("[INFO] Devam ediyor")

    def on_stop(self) -> None:
        if self.streamer:
            self.streamer.stop()
            self.append_console("[INFO] Durduruluyor")

    # Macro controls
    def start_macro(self, parallel: bool) -> None:
        if not self.serial_manager.is_connected():
            QMessageBox.warning(self, "Uyari", "Once seri baglanin")
            return
        counts = {
            "X+": self.spin_xp.value(),
            "X-": self.spin_xm.value(),
            "Y+": self.spin_yp.value(),
            "Y-": self.spin_ym.value(),
            "Z+": self.spin_zp.value(),
            "Z-": self.spin_zm.value(),
        }
        if sum(counts.values()) == 0:
            QMessageBox.information(self, "Bilgi", "Gonderilecek adim yok")
            return
        if self.macro_runner and self.macro_runner.isRunning():
            QMessageBox.information(self, "Bilgi", "Makro zaten calisiyor")
            return
        self.macro_runner = MacroRunner(self.serial_manager, counts, parallel, self.macro_delay.value())
        self.macro_runner.sent.connect(lambda t: self.append_console(f"> {t}"))
        self.macro_runner.finished_ok.connect(lambda: self.append_console("[INFO] Makro bitti"))
        self.macro_runner.failed.connect(lambda e: self.append_console(f"[HATA] {e}"))
        self.macro_runner.start()

    def stop_macro(self) -> None:
        if self.macro_runner and self.macro_runner.isRunning():
            self.macro_runner.stop()
            self.append_console("[INFO] Makro durduruluyor")

    # Steps file controls
    def on_steps_browse(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Adimlar dosyasi sec", "", "Text Files (*.txt);;All Files (*.*)")
        if path:
            self.steps_path.setText(path)

    def on_steps_start(self) -> None:
        if not self.serial_manager.is_connected():
            QMessageBox.warning(self, "Uyari", "Once seri baglanin")
            return
        if self.steps_runner and self.steps_runner.isRunning():
            QMessageBox.information(self, "Bilgi", "Calistirici zaten calisiyor")
            return
        path = self.steps_path.text().strip()
        if not path:
            QMessageBox.warning(self, "Uyari", "Dosya secin")
            return
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read()
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "Hata", f"Dosya okunamadi: {exc}")
            return
        self.steps_runner = StepsFileRunner(self.serial_manager, content, self.steps_delay.value())
        self.steps_runner.sent.connect(lambda t: self.append_console(f"> {t}"))
        self.steps_runner.finished_ok.connect(lambda: self.append_console("[INFO] Adimlar bitti"))
        self.steps_runner.failed.connect(lambda e: self.append_console(f"[HATA] {e}"))
        self.steps_runner.start()

    def on_steps_stop(self) -> None:
        if self.steps_runner and self.steps_runner.isRunning():
            self.steps_runner.stop()
            self.append_console("[INFO] Adimlar durduruluyor")

    def on_steps_preview(self) -> None:
        path = self.steps_path.text().strip()
        if not path:
            QMessageBox.warning(self, "Uyari", "Adimlar dosyasi secin")
            return
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read()
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "Hata", f"Dosya okunamadi: {exc}")
            return
        scale = float(self.steps_mm.value())
        segments = parse_steps_text_to_segments(content, mm_per_token=scale)
        self.toolview.draw_paths(segments)

    # Manual controls protocol (basit)
    def send_manual(self, token: str) -> None:
        self.serial_manager.write_line(token)


def main() -> None:
    app = QApplication(sys.argv)
    w = MainWindow()
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()

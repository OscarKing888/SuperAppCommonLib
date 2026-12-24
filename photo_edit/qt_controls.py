"""Small reusable photo controls. Pixel algorithms and persistence live elsewhere."""
from __future__ import annotations

import math

from .tone_curve import BAND_NAMES, ToneCurve, spline_samples

try:
    from PyQt6.QtCore import Qt, QPointF, QRectF, pyqtSignal, QSignalBlocker
    from PyQt6.QtGui import QColor, QPainter, QPen, QPainterPath, QConicalGradient, QRadialGradient, QPalette, QTransform
    from PyQt6.QtWidgets import (QWidget, QSlider, QDoubleSpinBox, QHBoxLayout,
                                 QFormLayout, QCheckBox, QPushButton)
except ImportError:
    from PyQt5.QtCore import Qt, QPointF, QRectF, pyqtSignal, QSignalBlocker
    from PyQt5.QtGui import QColor, QPainter, QPen, QPainterPath, QConicalGradient, QRadialGradient, QPalette, QTransform
    from PyQt5.QtWidgets import (QWidget, QSlider, QDoubleSpinBox, QHBoxLayout,
                                 QFormLayout, QCheckBox, QPushButton)

_ORIENT = getattr(Qt,"Orientation",Qt)
_FOCUS = getattr(Qt,"FocusPolicy",Qt)
_BUTTON = getattr(Qt,"MouseButton",Qt)
_KEY = getattr(Qt,"Key",Qt)
_ALIGN = getattr(Qt,"AlignmentFlag",Qt)
_ROLE = getattr(QPalette,"ColorRole",QPalette)
_HINT = getattr(QPainter,"RenderHint",QPainter)
_RGB_COLORS = ("#e95c5c", "#49b968", "#599ae9")


def _position(event):
    return event.position() if hasattr(event,"position") else QPointF(event.pos())


def _histogram_paths(histogram):
    """仅在收到新统计时生成一次归一化路径，顶部统计和所有曲线按各自图框绘制。"""
    if not histogram or not histogram["samples"]:
        return ()
    channels = histogram["channels"]
    peak = max(1, max(int(max(values)) for values in channels))
    paths = []
    for values in channels:
        path = QPainterPath(QPointF(0, 1))
        for i, value in enumerate(values):
            path.lineTo(i / 255, 1 - float(value) / peak)
        path.lineTo(1, 1)
        path.closeSubpath()
        paths.append(path)
    return tuple(paths)


def _draw_histogram(painter, box, paths, *, background=False):
    transform = QTransform().translate(box.left(), box.top()).scale(box.width(), box.height())
    for path, rgb in zip(paths, _RGB_COLORS):
        outline = transform.map(path)
        color = QColor(rgb)
        color.setAlpha(70 if background else 80)
        painter.fillPath(outline, color)
        color.setAlpha(130 if background else 255)
        painter.strokePath(outline, QPen(color, 1))


class ScalarEditor(QWidget):
    changed = pyqtSignal(float,bool)

    def __init__(self, minimum=-100, maximum=100, decimals=0, parent=None):
        super().__init__(parent)
        self._scale = 10**decimals
        self._dragging = False
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0,0,0,0)
        self.slider = QSlider(_ORIENT.Horizontal,self)
        self.slider.setMinimumWidth(55)
        self.slider.setRange(round(minimum*self._scale),round(maximum*self._scale))
        self.spin = QDoubleSpinBox(self)
        self.spin.setDecimals(decimals)
        self.spin.setRange(minimum,maximum)
        self.spin.setSingleStep(1/self._scale)
        self.spin.setKeyboardTracking(False)
        self.spin.setMinimumWidth(66)
        layout.addWidget(self.slider,1)
        layout.addWidget(self.spin)
        self.slider.sliderPressed.connect(self._begin)
        self.slider.sliderReleased.connect(self._finish)
        self.slider.valueChanged.connect(self._slide)
        self.spin.valueChanged.connect(self._spin)

    def _begin(self):
        self._dragging = True

    def _finish(self):
        self._dragging = False
        self.changed.emit(self.value(),True)

    def _slide(self, value):
        with QSignalBlocker(self.spin):
            self.spin.setValue(value/self._scale)
        self.changed.emit(self.value(),not self._dragging)

    def _spin(self, value):
        with QSignalBlocker(self.slider):
            self.slider.setValue(round(value*self._scale))
        self.changed.emit(value,True)

    def value(self):
        return self.spin.value()

    def set_range(self, minimum, maximum):
        """同步两端约束，不把范围收紧时 Qt 的自动截断当成一次用户编辑。"""
        with QSignalBlocker(self.spin), QSignalBlocker(self.slider):
            self.spin.setRange(minimum, maximum)
            self.slider.setRange(round(minimum * self._scale), round(maximum * self._scale))

    def set_value(self, value):
        with QSignalBlocker(self.spin),QSignalBlocker(self.slider):
            self.spin.setValue(float(value))
            self.slider.setValue(round(float(value)*self._scale))


class CurveEditor(QWidget):
    changed = pyqtSignal(object,bool)

    def __init__(self, parent=None, *, smooth=False, camera_raw=False):
        super().__init__(parent)
        self.setMinimumSize(150, 176 if smooth else 150)
        self.setFocusPolicy(_FOCUS.StrongFocus)
        self.setAccessibleName("曲线控制点编辑器")
        self.selected = -1
        self._dragging = False
        self._grab_y = 0.
        self._moved = False
        self._smooth = smooth
        self._camera_raw = camera_raw
        self._hovered = None
        self._range_cache = None
        self.histogram_paths = ()
        self.tone = None
        self.set_points([])

    def set_histogram_paths(self, paths):
        """更新只读背景，保留通道、控制点选择和当前手势。"""
        self.histogram_paths = paths
        self.update()

    def set_points(self, points, *, tone=None):
        if (tone is None) != (self.tone is None):
            self._hovered = None
            self.setMouseTracking(tone is not None)
        self.tone = tone
        if tone is not None:
            points = tone.points
            self.selected = self.selected if self.selected in (1, 2, 3) else 2
            self.setToolTip("色带显示可调范围。在分区内上下拖动，黑白端点固定。左右键选择分区，上下键微调。")
        else:
            self.setToolTip("点击添加控制点，拖动调整。方向键微调；Delete 删除内部点。最多 16 个点。")
        self.points = [list(p) for p in points] if points else [[0.,0.],[1.,1.]]
        self.selected = min(self.selected,len(self.points)-1)
        self.update()

    def plot_rect(self):
        return QRectF(self.rect()).adjusted(14,10,-12,-max(22,self.fontMetrics().height()+8))

    def _point(self, pair):
        box = self.plot_rect()
        return QPointF(box.left()+pair[0]*box.width(),box.bottom()-pair[1]*box.height())

    def _value(self, point):
        box = self.plot_rect()
        return [max(0.,min(1.,(point.x()-box.left())/box.width())),
                max(0.,min(1.,(box.bottom()-point.y())/box.height()))]

    def _band_at(self, point):
        x, _ = self._value(point)
        return min(range(3), key=lambda i: abs(self.points[i+1][0] - x))

    def select_band(self, band):
        self._hovered = None
        self.selected = band + 1
        self.update()

    @property
    def preview_band(self):
        """悬停仅预览。拖动时始终按落下的分区限幅，横向跨区也不切换。"""
        if self.tone is None:
            return None
        return self.selected - 1 if self._hovered is None else self._hovered

    def _move(self, x, y, commit):
        if self.selected<0:
            return
        index = self.selected
        if self.tone is not None:
            band = index - 1
            adjusted = self.tone.adjust(band, y * 255 - self.tone.inputs[band])
            if adjusted != self.tone:
                self.set_points([], tone=adjusted)
                self._moved = True
                self.changed.emit([p[:] for p in self.points], commit)
            return
        lower = self.points[index-1][0]+1/255 if index else 0
        upper = self.points[index+1][0]-1/255 if index+1<len(self.points) else 1
        self.points[index] = [max(lower,min(upper,x)),max(0.,min(1.,y))]
        self.changed.emit([p[:] for p in self.points],commit)
        self.update()

    def mousePressEvent(self,event):
        if event.button()!=_BUTTON.LeftButton or not self.plot_rect().contains(_position(event)):
            return super().mousePressEvent(event)
        self.setFocus()
        point = _position(event)
        if self.tone is not None:
            # 分区内任意位置都能拖动。保留按下时的偏移，单击选区不会改变配方。
            self.select_band(self._band_at(point))
            self._grab_y = self._point(self.points[self.selected]).y() - point.y()
            self._dragging = True
            self._moved = False
            return
        distances = [(self._point(p)-point).manhattanLength() for p in self.points]
        index = min(range(len(distances)),key=distances.__getitem__)
        if distances[index]<14:
            self.selected = index
        elif len(self.points)<16:
            value = self._value(point)
            if min(abs(p[0]-value[0]) for p in self.points)<1/255:
                return
            self.points.append(value)
            self.points.sort(key=lambda p:p[0])
            self.selected = self.points.index(value)
            self.changed.emit([p[:] for p in self.points],False)
        else:
            return
        self._dragging = True
        self.update()

    def mouseMoveEvent(self,event):
        if self._dragging:
            position = _position(event)
            if self.tone is not None:
                position.setY(position.y() + self._grab_y)
            self._move(*self._value(position), False)
        elif self.tone is not None:
            point = _position(event)
            hovered = self._band_at(point) if self.plot_rect().contains(point) else None
            if hovered != self._hovered:
                self._hovered = hovered
                self.update()

    def leaveEvent(self, event):
        self._hovered = None
        self.update()
        super().leaveEvent(event)

    def hideEvent(self, event):
        # 拖动中切页会丢失释放事件，重新显示后悬停不得继续编辑。
        self._dragging = False
        self._hovered = None
        super().hideEvent(event)

    def mouseReleaseEvent(self,event):
        if self._dragging and event.button()==_BUTTON.LeftButton:
            self._dragging = False
            if self.tone is None or self._moved:
                self.changed.emit([p[:] for p in self.points],True)

    def keyPressEvent(self,event):
        if self.selected<0:
            self.selected = 0
        key = event.key()
        if self.tone is not None:
            self._hovered = None
            if key in (_KEY.Key_Delete, _KEY.Key_Backspace):
                return  # 分区点不可删除，按键也不应传给照片列表。
            if key in (_KEY.Key_Left, _KEY.Key_Right):
                self.selected = max(1, min(3, self.selected + (1 if key == _KEY.Key_Right else -1)))
                self.update()
                return
            if key not in (_KEY.Key_Up, _KEY.Key_Down):
                return super().keyPressEvent(event)
        if key in (_KEY.Key_Delete,_KEY.Key_Backspace) and 0<self.selected<len(self.points)-1:
            self.points.pop(self.selected)
            self.selected = min(self.selected,len(self.points)-1)
            self.changed.emit([p[:] for p in self.points],True)
            self.update()
            return
        delta = {_KEY.Key_Left:(-1,0),_KEY.Key_Right:(1,0),_KEY.Key_Up:(0,1),_KEY.Key_Down:(0,-1)}.get(key)
        if delta:
            x,y = self.points[self.selected]
            self._move(x+delta[0]/255,y+delta[1]/255,True)
            return
        super().keyPressEvent(event)

    def _curve_path(self, points, box):
        samples = (spline_samples(points, max(1, int(box.width())), camera_raw=self._camera_raw)
                   if self._smooth else iter(points))
        left, bottom, width, height = box.left(), box.bottom(), box.width(), box.height()
        path = QPainterPath(self._point(next(samples)))
        for x, y in samples:
            path.lineTo(left + x * width, bottom - y * height)
        return path

    def _draw_range(self, painter, box, band):
        low, high = self.tone.bounds(band)
        # 同一区内拖动时，另两点固定，两条极限曲线也固定。每张图只保留最近一条色带。
        key = (box, self.tone.adjust(band, low), self.tone.adjust(band, high))
        if self._range_cache is None or self._range_cache[0] != key:
            area = self._curve_path(key[1].points, box)
            area.connectPath(self._curve_path(key[2].points, box).toReversed())
            area.closeSubpath()
            self._range_cache = key, area
        shade = self.palette().color(_ROLE.Highlight)
        shade.setAlpha(46)
        painter.fillPath(self._range_cache[1], shade)
        shade.setAlpha(135)
        painter.strokePath(self._range_cache[1], QPen(shade, 1))

    def paintEvent(self,event):
        painter = QPainter(self)
        painter.setRenderHint(_HINT.Antialiasing)
        palette,box = self.palette(),self.plot_rect()
        painter.fillRect(box,palette.color(_ROLE.Base))
        if self.histogram_paths:
            painter.save()
            painter.setClipRect(box)
            _draw_histogram(painter, box, self.histogram_paths, background=True)
            painter.restore()
        grid = palette.color(_ROLE.Mid)
        grid.setAlpha(100)
        painter.setPen(grid)
        band = self.preview_band
        active = band + 1 if band is not None else self.selected
        if band is not None:
            centers = [self._point(p).x() for p in self.points[1:-1]]
            edges = [box.left(), (centers[0]+centers[1])/2, (centers[1]+centers[2])/2, box.right()]
            left, right = edges[band:band+2]
            shade = palette.color(_ROLE.Highlight)
            shade.setAlpha(16)
            painter.fillRect(QRectF(left, box.top(), right-left, box.height()), shade)
            for x in edges:
                painter.drawLine(QPointF(x, box.top()), QPointF(x, box.bottom()))
        for i in range(5):
            x,y = box.left()+box.width()*i/4,box.top()+box.height()*i/4
            if self.tone is None:
                painter.drawLine(QPointF(x,box.top()),QPointF(x,box.bottom()))
            painter.drawLine(QPointF(box.left(),y),QPointF(box.right(),y))
        painter.drawLine(box.bottomLeft(),box.topRight())
        if band is not None and self.isEnabled():
            self._draw_range(painter, box, band)
        painter.setPen(QPen(palette.color(_ROLE.Highlight),2))
        painter.drawPath(self._curve_path(self.points, box))
        for index,point in enumerate(self.points):
            painter.setBrush(palette.color(_ROLE.Highlight if index==active else _ROLE.Base))
            painter.drawEllipse(self._point(point),4,4)
        painter.setPen(palette.color(_ROLE.Text))
        text = "输入 → 输出"
        if active>=0:
            x,y = self.points[active]
            text = f"{round(x*255)} → {round(y*255)}"
            if band is not None:
                text = f"{BAND_NAMES[band]}   {text}"
                low, high = self.tone.bounds(band)
                detail = f"{text}     偏移 {low:+d} 至 {high:+d}"
                if self.fontMetrics().horizontalAdvance(detail) <= self.width() - 8:
                    text = detail
        height = self.fontMetrics().height()+2
        painter.drawText(QRectF(0,self.height()-height,self.width(),height),_ALIGN.AlignCenter,text)


class ToneCurveEditor(QWidget):
    """总曲线分区与自由点编辑。输入输出均为 0–1 点对，空列表代表重置为直线。"""

    changed = pyqtSignal(object, bool)

    def __init__(self, parent=None, *, camera_raw=False):
        super().__init__(parent)
        body = QFormLayout(self)
        body.setContentsMargins(0, 0, 0, 0)
        body.setRowWrapPolicy(getattr(QFormLayout, "RowWrapPolicy", QFormLayout).WrapLongRows)
        body.setFieldGrowthPolicy(getattr(QFormLayout, "FieldGrowthPolicy", QFormLayout).AllNonFixedFieldsGrow)
        self.protection = QCheckBox("分区调节（保护黑白点）", self)
        self.protection.setToolTip("按暗部、中灰和高光调节，自动限制范围。取消勾选可自由增删曲线点。")
        self.protection.setChecked(True)
        self.protection.toggled.connect(self._refresh)
        body.addRow(self.protection)
        self.graph = CurveEditor(self, smooth=True, camera_raw=camera_raw)
        self.graph.changed.connect(self._change)
        body.addRow(self.graph)
        self.band_editors = []
        for index, name in enumerate(BAND_NAMES):
            control = ScalarEditor(parent=self)
            control.setAccessibleName(name)
            control.slider.setAccessibleName(name + "滑块")
            control.spin.setAccessibleName(name + "数值")
            control.slider.sliderPressed.connect(lambda i=index: self.graph.select_band(i))
            control.changed.connect(lambda value, commit, i=index: self._adjust(i, value, commit))
            self.band_editors.append(control)
            body.addRow(name, control)
        self.reset_button = QPushButton(self)
        self.reset_button.clicked.connect(self._reset)
        body.addRow(self.reset_button)
        self._master = True
        self._points = []
        self._drag_start = None
        self._refresh()

    def set_points(self, points, *, master=True):
        """静默恢复原始点。开关只切换编辑方式，切换通道时不改写配方。"""
        points = list(map(tuple, points))
        if self._points == points and self._master == master:
            return
        self._master = master
        self._points = points
        self._refresh()

    def _refresh(self):
        # 只有能无损表示的总曲线允许分区。自定义点和单色通道继续自由编辑。
        curve = ToneCurve.from_points(self._points) if self._master else None
        self.protection.setVisible(curve is not None)
        self.reset_button.setText("重置为分区曲线" if self._master and curve is None else "重置当前曲线")
        tone = curve if self.protection.isChecked() else None
        self.graph.set_points(self._points, tone=tone)
        for index, control in enumerate(self.band_editors):
            self.layout().labelForField(control).setVisible(tone is not None)
            control.setVisible(tone is not None)
            if tone is not None:
                low, high = tone.bounds(index)
                control.set_range(low, high)
                control.set_value(tone.offsets[index])
                control.setToolTip(f"输入灰阶 {tone.inputs[index]}，可调偏移 {low:+d} 至 {high:+d}。")

    def _change(self, points, commit):
        if not commit and self._drag_start is None:
            self._drag_start = self._points
        if commit:
            # 从直线拖出又拖回时，保留旧配方原有的空列表、两点或五点表示。
            if self.graph.tone is not None and list(map(tuple, points)) == ToneCurve().points:
                initial = self._drag_start or []
                points = initial if ToneCurve.from_points(initial) == ToneCurve() else []
            self._drag_start = None
        self.set_points(points, master=self._master)
        self.changed.emit(points, commit)

    def _adjust(self, index, value, commit):
        tone = self.graph.tone
        if tone is not None:
            self.graph.select_band(index)
            curve = tone.adjust(index, value)
            # 仅点击滑块手柄也有释放信号，不能因此把未编辑的直线改写为五点。
            if curve != tone or (commit and self._drag_start is not None):
                self._change(curve.points, commit)

    def hideEvent(self, event):
        self._drag_start = None
        super().hideEvent(event)

    def _reset(self):
        if self._master:
            self.protection.setChecked(True)
        self._change([], True)


class ColorWheel(QWidget):
    changed = pyqtSignal(float,float,bool)

    def __init__(self,parent=None):
        super().__init__(parent)
        self.hue,self.saturation = 0.,0.
        self._dragging = False
        self.setMinimumSize(100,100)
        self.setMaximumSize(200,200)
        self.setFocusPolicy(_FOCUS.StrongFocus)
        self.setAccessibleName("色相与饱和度色轮")
        self.setToolTip("拖动选择颜色；左右键调整色相，上下键调整饱和度。")

    def set_value(self,hue,saturation):
        self.hue,self.saturation = float(hue),float(saturation)
        self.update()

    def _geometry(self):
        radius = max(1,min(self.width(),self.height())/2-7)
        return QPointF(self.width()/2,self.height()/2),radius

    def _pick(self,point,commit=False):
        center,radius = self._geometry()
        dx,dy = point.x()-center.x(),center.y()-point.y()
        self.hue = math.degrees(math.atan2(dy,dx))%360
        self.saturation = min(100.,math.hypot(dx,dy)/radius*100)
        self.changed.emit(self.hue,self.saturation,commit)
        self.update()

    def mousePressEvent(self,event):
        if event.button()==_BUTTON.LeftButton:
            self.setFocus()
            self._dragging = True
            self._pick(_position(event))

    def mouseMoveEvent(self,event):
        if self._dragging:
            self._pick(_position(event))

    def mouseReleaseEvent(self,event):
        if self._dragging and event.button()==_BUTTON.LeftButton:
            self._dragging = False
            self._pick(_position(event),True)

    def keyPressEvent(self,event):
        key = event.key()
        if key in (_KEY.Key_Left,_KEY.Key_Right):
            self.hue = (self.hue+(-1 if key==_KEY.Key_Left else 1))%360
        elif key in (_KEY.Key_Up,_KEY.Key_Down):
            self.saturation = max(0.,min(100.,self.saturation+(1 if key==_KEY.Key_Up else -1)))
        else:
            return super().keyPressEvent(event)
        self.changed.emit(self.hue,self.saturation,True)
        self.update()

    def paintEvent(self,event):
        painter = QPainter(self)
        painter.setRenderHint(_HINT.Antialiasing)
        center,radius = self._geometry()
        gradient = QConicalGradient(center,0)
        for i in range(7):
            gradient.setColorAt(i/6,QColor.fromHsv(round(i*60)%360,255,255))
        painter.setPen(QPen(self.palette().color(_ROLE.Mid),1))
        painter.setBrush(gradient)
        painter.drawEllipse(center,radius,radius)
        radial = QRadialGradient(center,radius)
        radial.setColorAt(0,QColor(255,255,255,255))
        radial.setColorAt(1,QColor(255,255,255,0))
        painter.setBrush(radial)
        painter.drawEllipse(center,radius,radius)
        angle = math.radians(self.hue)
        marker = center+QPointF(math.cos(angle),-math.sin(angle))*radius*self.saturation/100
        painter.setBrush(QColor.fromHsv(round(self.hue)%360,round(self.saturation*2.55),255))
        painter.setPen(QPen(QColor("black"),3))
        painter.drawEllipse(marker,5,5)
        painter.setPen(QPen(QColor("white"),1))
        painter.drawEllipse(marker,5,5)


class HistogramView(QWidget):
    paths_changed = pyqtSignal(object)

    def __init__(self,parent=None):
        super().__init__(parent)
        self.histogram = None
        self.histogram_paths = ()
        self.setMinimumHeight(108)
        self.setMaximumHeight(160)
        self.setAccessibleName("RGB 直方图与溢出统计")

    def set_histogram(self, histogram):
        self.histogram = histogram
        self.histogram_paths = _histogram_paths(histogram)
        self.paths_changed.emit(self.histogram_paths)
        self.update()

    def paintEvent(self,event):
        painter = QPainter(self)
        painter.setRenderHint(_HINT.Antialiasing)
        palette = self.palette()
        box = QRectF(self.rect()).adjusted(4,4,-4,-26)
        painter.fillRect(box,palette.color(_ROLE.Base))
        painter.setPen(palette.color(_ROLE.Text))
        if not self.histogram:
            painter.drawText(box,_ALIGN.AlignCenter,"等待编辑预览…")
            return
        _draw_histogram(painter, box, self.histogram_paths)
        count = max(1,self.histogram["samples"])
        text = f"阴影溢出 {self.histogram['shadows']/count:.1%}   高光溢出 {self.histogram['highlights']/count:.1%}"
        painter.setPen(palette.color(_ROLE.Text))
        painter.drawText(QRectF(0,self.height()-24,self.width(),24),_ALIGN.AlignCenter,text)

"""Editable preview surface. Handles and box guides are never exported."""
import copy
from qt_compat import QtCore,QtGui,QtWidgets

GEOMETRY_KEYS = ("x","y","width","height")
HANDLES = ((-1,-1),(0,-1),(1,-1),(-1,0),(1,0),(-1,1),(0,1),(1,1))


def event_position(event):
    return event.position() if hasattr(event,"position") else QtCore.QPointF(event.pos())


def dragged_geometry(original,dx,dy,handle=None,*,max_size=100):
    """Deltas use percent of the full canvas, not the containing widget."""
    values = {key:float(original[key]) for key in GEOMETRY_KEYS}
    if handle is None:
        # Match the position editor: the BOX CENTER may be anywhere in 0..100.
        # A full-frame/edge-crossing picture is intentional, not an error to
        # repair. Moving X must never snap its unrelated Y back into the frame.
        values["x"] = max(0,min(100,values["x"]+dx))
        values["y"] = max(0,min(100,values["y"]+dy))
        return values
    if max_size > 100:
        left, right = values['x']-values['width']/2, values['x']+values['width']/2
        top, bottom = values['y']-values['height']/2, values['y']+values['height']/2
        hx, hy = handle
        if hx < 0:
            left = max(right-max_size, -right, min(right-1, 200-right, left+dx))
        elif hx > 0:
            right = min(left+max_size, 200-left, max(left+1, -left, right+dx))
        if hy < 0:
            top = max(bottom-max_size, -bottom, min(bottom-1, 200-bottom, top+dy))
        elif hy > 0:
            bottom = min(top+max_size, 200-top, max(top+1, -top, bottom+dy))
        return {'x':(left+right)/2, 'y':(top+bottom)/2,
                'width':max(1,min(max_size,right-left)), 'height':max(1,min(max_size,bottom-top))}
    left,right = max(0,values["x"]-values["width"]/2),min(100,values["x"]+values["width"]/2)
    top,bottom = max(0,values["y"]-values["height"]/2),min(100,values["y"]+values["height"]/2)
    # Existing off-canvas boxes are brought into view when resized.
    if right-left < 1:
        left = max(0,min(99,left))
        right = left+1
    if bottom-top < 1:
        top = max(0,min(99,top))
        bottom = top+1
    hx,hy = handle
    if hx < 0:
        left = max(0,min(right-1,left+dx))
    elif hx > 0:
        right = max(left+1,min(100,right+dx))
    if hy < 0:
        top = max(0,min(bottom-1,top+dy))
    elif hy > 0:
        bottom = max(top+1,min(100,bottom+dy))
    # Subtraction near the minimum can yield 0.99999999999999 and fail validation.
    return {"x":(left+right)/2,"y":(top+bottom)/2,
            "width":max(1,min(100,right-left)),"height":max(1,min(100,bottom-top))}


class Preview(QtWidgets.QWidget):
    copyRequested = QtCore.pyqtSignal()
    pasteRequested = QtCore.pyqtSignal()
    layerSelected = QtCore.pyqtSignal(str)
    geometryEdited = QtCore.pyqtSignal(str,object)
    geometryCommitted = QtCore.pyqtSignal()
    guidesToggled = QtCore.pyqtSignal(bool)
    snappingToggled = QtCore.pyqtSignal(bool)
    orderRequested = QtCore.pyqtSignal(str,int)

    def __init__(self,parent=None):
        super().__init__(parent)
        self.setMinimumSize(220,240)
        self.setMouseTracking(True)
        self.setFocusPolicy(QtCore.Qt.FocusPolicy.StrongFocus)
        self.setToolTip("亮边框内是导出画布；外侧空白不属于视频。点击文本框选择；拖动框内移动，拖边角缩放。Esc取消当前拖动。辅助线不会导出。")
        self.background,self.overlay = QtGui.QImage(),QtGui.QImage()
        self.canvas_size = QtCore.QSize(1080,1920)
        self.background_zoom = 1.0
        self.cover,self.show_bounds = False,True
        self.layers,self.selected_id = [],""
        self.face_layouts = {}
        self._drag = None
        self._proxy = None
        self._pending_drag = None
        self.guides_visible, self.snapping_enabled = True, True
        self._alignment_guides = []
        self._hover_highlight = None
        self.setToolTip(self.toolTip()+' 右键可对齐、调整层级；拖动时智能吸附，按住Alt临时关闭。')

    @property
    def drag_active(self):
        return self._drag is not None and self._drag['changed']

    def set_drag_frame(self, frame, layers=()):
        self._proxy = (frame, {layer['id']: tuple(layer.get(key) for key in GEOMETRY_KEYS)
                               for layer in layers}) if frame is not None else None
        if self._drag is None:
            self._pending_drag = None

    def _drag_frame(self, layer, origin_box):
        if self._proxy is None:
            return None
        frame, geometry = self._proxy
        identifier = layer['id']
        if (frame.size != self.canvas_size or not frame.has_layer(identifier)
                or geometry.get(identifier) != tuple(layer[key] for key in GEOMETRY_KEYS)
                or origin_box.isEmpty()):
            return None
        return frame

    def set_guides_visible(self, enabled):
        self.guides_visible = bool(enabled)
        self.update()

    def set_snapping_enabled(self, enabled):
        self.snapping_enabled = bool(enabled)
        self._alignment_guides = []
        self.update()

    def set_hover_highlight(self, spec):
        """Highlight the affected region(s) of a hovered RPG equipment slot (never exported)."""
        new_val = copy.deepcopy(spec) if isinstance(spec, dict) else None
        if new_val != self._hover_highlight:
            self._hover_highlight = new_val
            self.update()

    def canvas_rect(self):
        target = QtCore.QSizeF(self.canvas_size)
        target.scale(QtCore.QSizeF(self.size()),QtCore.Qt.AspectRatioMode.KeepAspectRatio)
        return QtCore.QRectF((self.width()-target.width())/2,(self.height()-target.height())/2,
                             target.width(),target.height())

    def layer_rect(self,layer):
        from .size_modes import effective
        layer=effective(layer)
        canvas = self.canvas_rect()
        x,y = layer['x'],layer['y']
        if layer.get('position_reference') == 'face' and self.face_layouts.get(layer['id']):
            from .face_anchor import center_for
            cx,cy = center_for(layer, self.canvas_size.width(), self.canvas_size.height(), self.face_layouts[layer['id']])
            x,y = cx*100/self.canvas_size.width(), cy*100/self.canvas_size.height()
        return QtCore.QRectF(canvas.left()+canvas.width()*(x-layer["width"]/2)/100,
            canvas.top()+canvas.height()*(y-layer["height"]/2)/100,
            canvas.width()*layer["width"]/100,canvas.height()*layer["height"]/100)

    def display_layers(self):
        result = []
        for layer in self.layers:
            from .size_modes import effective
            layer=effective(layer)
            value = self.face_layouts.get(layer['id'])
            if layer.get('position_reference') == 'face' and value:
                from .face_anchor import center_for
                cx,cy = center_for(layer, self.canvas_size.width(), self.canvas_size.height(), value)
                layer = dict(layer, x=cx*100/self.canvas_size.width(), y=cy*100/self.canvas_size.height())
            result.append(layer)
        return result

    def editable_layers(self):
        return [layer for layer in self.layers if layer.get("enabled") and layer.get("opacity",100)>0
                and all(key in layer for key in GEOMETRY_KEYS)]

    def set_face_layouts(self, values):
        self.face_layouts = copy.deepcopy(values)
        self.update()

    def set_layers(self,layers,selected_id=""):
        self.layers = copy.deepcopy(layers)
        self.selected_id = selected_id
        valid = {v['id'] for v in layers if v.get('position_reference') == 'face'}
        self.face_layouts = {k:v for k,v in self.face_layouts.items() if k in valid}
        self.update()

    def handle_rects(self,layer):
        from .size_modes import is_full
        if is_full(layer):return []
        box = self.layer_rect(layer)
        return [(handle,QtCore.QRectF(box.center().x()+handle[0]*box.width()/2-4,
            box.center().y()+handle[1]*box.height()/2-4,8,8)) for handle in HANDLES]

    def hit_test(self,position):
        active = self.editable_layers()
        selected = next((layer for layer in active if layer["id"] == self.selected_id),None)
        if selected:
            for handle,rect in self.handle_rects(selected):
                if rect.adjusted(-3,-3,3,3).contains(position):
                    return selected,handle
        if not self.canvas_rect().contains(position):
            return None,None
        for layer in reversed(active):
            if self.layer_rect(layer).contains(position):
                return layer,None
        return None,None

    def paintEvent(self,_event):
        painter = QtGui.QPainter(self)
        try:
            painter.fillRect(self.rect(),QtGui.QColor("#20242a"))
            canvas = self.canvas_rect()
            self._paint_composition(painter, canvas)
            if self.background.isNull() and self.overlay.isNull() and not getattr(self, 'composite_planes', None):
                painter.setPen(QtGui.QColor("#eeeeee"))
                painter.drawText(canvas,QtCore.Qt.AlignmentFlag.AlignCenter,"选择背景视频／图片并填写标题／正文")
            if self.show_bounds:
                painter.setPen(QtGui.QPen(QtGui.QColor("#8299ac"), 1))
                painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
                painter.drawRect(canvas.adjusted(.5, .5, -.5, -.5))
            painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
            for layer in self.editable_layers():
                selected = layer["id"] == self.selected_id
                if not self.show_bounds and not selected:
                    continue
                box = self.layer_rect(layer)
                painter.setPen(QtGui.QPen(QtGui.QColor("#58c4ff" if selected else "#9fb8ca"),2 if selected else 1,
                    QtCore.Qt.PenStyle.SolidLine if selected else QtCore.Qt.PenStyle.DashLine))
                painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
                painter.drawRect(box)
                from .size_modes import effective
                dimensions=effective(layer)
                label = f"{layer['name']} · {dimensions['width']*self.canvas_size.width()/100:.0f} × {dimensions['height']*self.canvas_size.height()/100:.0f} px"
                font = QtGui.QFont(self.font())
                font.setPixelSize(12)
                painter.setFont(font)
                label_width = min(canvas.width(),painter.fontMetrics().horizontalAdvance(label)+12)
                label_rect = QtCore.QRectF(min(max(canvas.left(),box.left()),canvas.right()-label_width),
                    min(max(canvas.top(),box.top()),canvas.bottom()-20),label_width,20)
                painter.fillRect(label_rect,QtGui.QColor(20,38,52,220))
                painter.setPen(QtGui.QColor("#d8eeff"))
                painter.drawText(label_rect.adjusted(5,0,-5,0),QtCore.Qt.AlignmentFlag.AlignVCenter,label)
                if selected:
                    painter.setPen(QtGui.QPen(QtGui.QColor("#16394d"),1))
                    painter.setBrush(QtGui.QColor("#58c4ff"))
                    for _handle,rect in self.handle_rects(layer):
                        painter.drawRect(rect)
            if self.guides_visible and self._alignment_guides:
                painter.save()
                painter.setClipRect(canvas.adjusted(-1,-1,1,1))
                painter.setPen(QtGui.QPen(QtGui.QColor('#ed80d5'),1,QtCore.Qt.PenStyle.DashLine))
                for axis, value, _label in self._alignment_guides:
                    if axis == 'x':
                        coordinate = canvas.left()+canvas.width()*value/100
                        painter.drawLine(QtCore.QPointF(coordinate,canvas.top()),QtCore.QPointF(coordinate,canvas.bottom()))
                    else:
                        coordinate = canvas.top()+canvas.height()*value/100
                        painter.drawLine(QtCore.QPointF(canvas.left(),coordinate),QtCore.QPointF(canvas.right(),coordinate))
                painter.restore()
            if self._hover_highlight:
                self._paint_hover_highlight(painter, canvas, self._hover_highlight)
        finally:
            painter.end()

    def _paint_hover_highlight(self, painter, canvas, spec):
        mode = spec.get('mode', 'layer')
        disabled = bool(spec.get('disabled'))
        color = QtGui.QColor('#F59E0B' if disabled else (spec.get('color') or '#38BDF8'))
        boxes = []
        if mode == 'canvas':
            boxes.append(QtCore.QRectF(canvas))
        else:
            wanted_ids = set(spec.get('layer_ids') or ())
            if wanted_ids:
                for layer in self.layers:
                    if layer.get('id') in wanted_ids and all(k in layer for k in GEOMETRY_KEYS):
                        boxes.append(self.layer_rect(layer))
            for raw in spec.get('boxes') or ():
                if len(raw) >= 4:
                    bx, by, bw, bh = float(raw[0]), float(raw[1]), float(raw[2]), float(raw[3])
                    boxes.append(QtCore.QRectF(
                        canvas.left() + canvas.width() * (bx - bw / 2) / 100,
                        canvas.top() + canvas.height() * (by - bh / 2) / 100,
                        canvas.width() * bw / 100,
                        canvas.height() * bh / 100,
                    ))
        if not boxes:
            return
        painter.save()
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        painter.setClipRect(canvas.adjusted(-2, -2, 2, 2))
        # Dim outside area very slightly so the highlighted equipment zone pops
        if mode != 'canvas':
            dim_path = QtGui.QPainterPath()
            dim_path.addRect(canvas)
            cut_path = QtGui.QPainterPath()
            for b in boxes:
                cut_path.addRect(b)
            painter.fillPath(dim_path.subtracted(cut_path), QtGui.QColor(4, 10, 22, 85))
        for box in boxes:
            fill = QtGui.QColor(color)
            fill.setAlpha(38 if not disabled else 32)
            painter.fillRect(box, fill)
            if disabled:
                painter.save()
                painter.setClipRect(box)
                hatch = QtGui.QPen(QtGui.QColor(245, 158, 11, 72), 1.6)
                painter.setPen(hatch)
                span = int(box.height())
                for off in range(-span, int(box.width()) + 12, 14):
                    painter.drawLine(
                        QtCore.QPointF(box.left() + off, box.top()),
                        QtCore.QPointF(box.left() + off + box.height(), box.bottom()),
                    )
                painter.restore()
            glow = QtGui.QColor(color)
            glow.setAlpha(95)
            painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
            painter.setPen(QtGui.QPen(glow, 5.0))
            painter.drawRect(box)
            pen_style = QtCore.Qt.PenStyle.DashLine if disabled else QtCore.Qt.PenStyle.SolidLine
            painter.setPen(QtGui.QPen(color, 2.2, pen_style))
            painter.drawRect(box)
            # Precision HUD corner brackets
            arm = min(14.0, box.width() * 0.25, box.height() * 0.25)
            if arm >= 5.0:
                painter.setPen(QtGui.QPen(QtGui.QColor('#F8FAFC' if not disabled else '#FEF3C7'), 2.2))
                for sx, sy in ((1, 1), (-1, 1), (1, -1), (-1, -1)):
                    cx = box.left() if sx > 0 else box.right()
                    cy = box.top() if sy > 0 else box.bottom()
                    painter.drawLine(QtCore.QPointF(cx, cy), QtCore.QPointF(cx + sx * arm, cy))
                    painter.drawLine(QtCore.QPointF(cx, cy), QtCore.QPointF(cx, cy + sy * arm))
        # Floating label tag above/inside the first highlighted region
        label = str(spec.get('label') or '').strip()
        if label:
            first = boxes[0]
            font = QtGui.QFont(self.font())
            font.setPixelSize(12)
            font.setBold(True)
            painter.setFont(font)
            tw = min(canvas.width() - 8, painter.fontMetrics().horizontalAdvance(label) + 16)
            th = 22
            lx = min(max(canvas.left() + 4, first.left()), canvas.right() - tw - 4)
            ly = first.top() - th - 4 if first.top() - th - 4 >= canvas.top() + 4 else min(canvas.bottom() - th - 4, first.top() + 4)
            tag_rect = QtCore.QRectF(lx, ly, tw, th)
            painter.setPen(QtGui.QPen(color, 1.2))
            painter.setBrush(QtGui.QColor(10, 18, 34, 232))
            painter.drawRoundedRect(tag_rect, 5, 5)
            painter.setPen(QtGui.QColor('#FEF3C7' if disabled else '#E2F1FF'))
            painter.drawText(tag_rect.adjusted(6, 0, -6, 0), QtCore.Qt.AlignmentFlag.AlignVCenter | QtCore.Qt.AlignmentFlag.AlignLeft, label)
        painter.restore()

    def _paint_background(self, painter, canvas):
        painter.fillRect(canvas, QtCore.Qt.GlobalColor.black)
        painter.setRenderHint(QtGui.QPainter.RenderHint.SmoothPixmapTransform)
        if not self.background.isNull() and getattr(self, 'background_visible', True):
            size = QtCore.QSizeF(self.background.size())
            size.scale(canvas.size(), QtCore.Qt.AspectRatioMode.KeepAspectRatioByExpanding if self.cover
                       else QtCore.Qt.AspectRatioMode.KeepAspectRatio)
            size *= self.background_zoom
            rect = QtCore.QRectF(canvas.center().x()-size.width()/2, canvas.center().y()-size.height()/2, size.width(), size.height())
            painter.save(); painter.setClipRect(canvas); painter.drawImage(rect, self.background); painter.restore()
    def _paint_composition(self, painter, canvas, *, interactive=True):
        """The polygon editor reuses the exact composition without selection guides."""
        drag = (self._drag or self._pending_drag) if interactive else None
        frame = drag.get('frame') if drag else None
        if frame is not None and drag['changed']:
            layer = next((layer for layer in self.layers if layer['id'] == drag['id']), None)
            if layer is not None and canvas == drag['canvas']:
                box = self.layer_rect(layer)
                original = drag['box']
                if layer['kind'] == 'image' and not drag.get('face'):
                    # Pictures retain their proportions in the quick resize.
                    image_scale = min(box.width()/original.width(), box.height()/original.height())
                    size = original.size()*image_scale
                    box = QtCore.QRectF(box.center().x()-size.width()/2, box.center().y()-size.height()/2,
                                        size.width(), size.height())
                key = (self.background.cacheKey(), self.cover, self.background_zoom,
                       getattr(self, 'background_visible', True))
                if drag.get('planes_key') != key:
                    drag['planes'] = frame.layers_for_drag(canvas, drag['id'], self._paint_background)
                    drag['planes_key'] = key
                painter.setRenderHint(QtGui.QPainter.RenderHint.SmoothPixmapTransform)
                frame.paint_drag(painter, canvas, drag['planes'], original, box)
                return
        self._paint_background(painter, canvas)
        if getattr(self, 'composite_planes', None):
            for mode, image in self.composite_planes:
                painter.setCompositionMode({'normal': QtGui.QPainter.CompositionMode.CompositionMode_SourceOver,
                    'add': QtGui.QPainter.CompositionMode.CompositionMode_Plus,
                    'screen': QtGui.QPainter.CompositionMode.CompositionMode_Screen}[mode])
                painter.drawImage(canvas, image)
            painter.setCompositionMode(QtGui.QPainter.CompositionMode.CompositionMode_SourceOver)
        elif not self.overlay.isNull():
            painter.drawImage(canvas, self.overlay)

    def composition_image(self):
        size = self.canvas_size.scaled(QtCore.QSize(1200, 1200), QtCore.Qt.AspectRatioMode.KeepAspectRatio)
        image = QtGui.QImage(size, QtGui.QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(QtCore.Qt.GlobalColor.black)
        painter = QtGui.QPainter(image)
        try:
            self._paint_composition(painter, QtCore.QRectF(image.rect()), interactive=False)
        finally:
            painter.end()
        return image

    def create_context_menu(self, position):
        layer, _handle = self.hit_test(position)
        if layer:
            self.setFocus()
            self.selected_id = layer['id']
            self.layerSelected.emit(layer['id'])
            layer = next((v for v in self.editable_layers() if v['id'] == self.selected_id),None)
        menu = QtWidgets.QMenu(self)
        if layer:
            identifier = layer['id']
            menu.addAction('编辑此控件属性',lambda:self.layerSelected.emit(identifier))
            align = menu.addMenu('对齐到画布')
            from .preview_guides import aligned_geometry
            for title,horizontal,vertical in (('水平居中','center',None),('垂直居中',None,'center'),
                    ('画布正中','center','center'),('贴左边','left',None),('贴右边','right',None),
                    ('贴上边',None,'top'),('贴下边',None,'bottom')):
                action = align.addAction(title,lambda _checked=False,h=horizontal,v=vertical:
                    self.align_selected(h,v))
                action.setEnabled(aligned_geometry(layer,horizontal,vertical) is not None)
            order = menu.addMenu('调整层级')
            editable_ids = [v['id'] for v in self.layers]
            index = editable_ids.index(identifier)
            front = order.addAction('上移一层',lambda:self.orderRequested.emit(identifier,-1))
            back = order.addAction('下移一层',lambda:self.orderRequested.emit(identifier,1))
            front.setEnabled(index < len(editable_ids)-1); back.setEnabled(index > 0)
            menu.addSeparator()
        guides = menu.addAction('显示对齐辅助线'); guides.setCheckable(True); guides.setChecked(self.guides_visible)
        guides.toggled.connect(self.set_guides_visible); guides.toggled.connect(self.guidesToggled)
        snapping = menu.addAction('启用智能吸附'); snapping.setCheckable(True); snapping.setChecked(self.snapping_enabled)
        snapping.toggled.connect(self.set_snapping_enabled); snapping.toggled.connect(self.snappingToggled)
        return menu

    def contextMenuEvent(self,event):
        menu = self.create_context_menu(QtCore.QPointF(event.pos()))
        try: menu.exec(event.globalPos())
        finally: menu.deleteLater()

    def align_selected(self,horizontal=None,vertical=None):
        from .preview_guides import aligned_geometry
        layer = next((v for v in self.editable_layers() if v['id'] == self.selected_id),None)
        if layer:
            if layer.get('position_reference') == 'face':
                values = {key:layer[key] for key in GEOMETRY_KEYS}
                for axis,side in (('x',horizontal),('y',vertical)):
                    if side is not None: values[axis] = 50 if side == 'center' else 0 if side in {'left','top'} else 100
            else: values = aligned_geometry(layer,horizontal,vertical)
            if values is not None and any(layer[key] != values[key] for key in GEOMETRY_KEYS):
                layer.update(values)
                self.geometryEdited.emit(layer['id'],values)
                self.geometryCommitted.emit()
                self.update()

    def mousePressEvent(self,event):
        if event.button() != QtCore.Qt.MouseButton.LeftButton:
            return super().mousePressEvent(event)
        position = event_position(event)
        layer,handle = self.hit_test(position)
        if not layer:
            return super().mousePressEvent(event)
        identifier = layer["id"]
        self.setFocus()
        self.selected_id = identifier
        self.layerSelected.emit(identifier)
        # Focus-out commits and selection callbacks may replace the preview's
        # copied layers. Never begin a drag using the earlier hit-test snapshot.
        layer = next((item for item in self.editable_layers() if item["id"] == identifier), None)
        from .size_modes import is_full
        if layer and is_full(layer):
            self._drag=None;self.update();event.accept();return
        self._drag = None
        if layer:
            box = self.layer_rect(layer)
            self._drag = {"id": identifier, "origin": position, "values": {key: layer[key] for key in GEOMETRY_KEYS},
                          "handle": handle, "changed": False, "box": box, "canvas": self.canvas_rect(),
                          "frame": self._drag_frame(layer, box), "face": layer.get('position_reference') == 'face',
                          "targets": self.display_layers()}
        self.update()
        event.accept()

    def mouseMoveEvent(self,event):
        position = event_position(event)
        if self._drag:
            canvas = self.canvas_rect()
            delta = position-self._drag["origin"]
            # A click (or tiny hand jitter) only selects. In particular, do not
            # run the drag clamping code on a deliberately edge-crossing layer.
            if not self._drag["changed"] and delta.manhattanLength() < QtWidgets.QApplication.startDragDistance():
                event.accept()
                return
            layer = next((layer for layer in self.layers if layer["id"] == self._drag["id"]),None)
            if not self._drag['changed'] and self._drag['frame'] is None and layer is not None:
                self._drag['frame'] = self._drag_frame(layer, self._drag['box'])
            from .layers import MAX_VISUAL_SIZE_PERCENT
            values = dragged_geometry(self._drag["values"],delta.x()*100/canvas.width(),delta.y()*100/canvas.height(),self._drag["handle"],
                max_size=MAX_VISUAL_SIZE_PERCENT if layer and layer['kind'] == 'image' else 100)
            previous_guides = self._alignment_guides
            self._alignment_guides = []
            face = bool(layer and layer.get('position_reference') == 'face')
            if face and self._drag['handle']:
                hx,hy = self._drag['handle']; original = self._drag['values']
                values = dict(original, width=max(1,min(MAX_VISUAL_SIZE_PERCENT,original['width']+2*hx*delta.x()*100/canvas.width())),
                              height=max(1,min(MAX_VISUAL_SIZE_PERCENT,original['height']+2*hy*delta.y()*100/canvas.height())))
            if self.snapping_enabled and face and not self._drag['handle'] and not event.modifiers() & QtCore.Qt.KeyboardModifier.AltModifier:
                from .preview_guides import targets
                for axis,pixels in (('x',canvas.width()),('y',canvas.height())):
                    choices = [(abs(target-values[axis]),target,name) for target,name in targets(self._drag['targets'],layer['id'],axis) if 0 <= target <= 100]
                    gap,target,name = min(choices)
                    if gap*pixels/100 <= 6:
                        values[axis] = target; self._alignment_guides.append((axis,target,name))
            if self.snapping_enabled and not face and not event.modifiers() & QtCore.Qt.KeyboardModifier.AltModifier:
                from .preview_guides import snapped_geometry
                values,self._alignment_guides = snapped_geometry(values,self._drag['targets'],self._drag['id'],
                    (canvas.width(),canvas.height()),handle=self._drag['handle'],
                    max_size=MAX_VISUAL_SIZE_PERCENT if layer and layer['kind'] == 'image' else 100)
            if layer and any(layer[key] != values[key] for key in GEOMETRY_KEYS):
                layer.update(values)
                self._drag["changed"] = True
                self.update()
            elif self._alignment_guides != previous_guides:
                self.update()
            event.accept()
            return
        layer,handle = self.hit_test(position)
        cursor = QtCore.Qt.CursorShape.OpenHandCursor if layer else QtCore.Qt.CursorShape.ArrowCursor
        if handle:
            hx,hy = handle
            cursor = (QtCore.Qt.CursorShape.SizeVerCursor if not hx else QtCore.Qt.CursorShape.SizeHorCursor if not hy else
                QtCore.Qt.CursorShape.SizeFDiagCursor if hx == hy else QtCore.Qt.CursorShape.SizeBDiagCursor)
        self.setCursor(cursor)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self,event):
        if self._drag and event.button() == QtCore.Qt.MouseButton.LeftButton:
            self.mouseMoveEvent(event)
            drag, self._drag = self._drag, None
            self._alignment_guides = []
            layer = next((layer for layer in self.layers if layer['id'] == drag['id']), None)
            if drag['changed'] and layer is not None:
                values = {key: layer[key] for key in GEOMETRY_KEYS}
                if values != drag['values']:
                    self._pending_drag = drag if drag['frame'] is not None else None
                    self.geometryEdited.emit(layer['id'], values)
                self.geometryCommitted.emit()
            self.update()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def cancel_drag(self):
        self._alignment_guides = []
        if self._drag:
            drag,self._drag = self._drag,None
            layer = next((layer for layer in self.layers if layer["id"] == drag["id"]),None)
            if layer and drag["changed"]:
                layer.update(drag["values"])
                self.geometryEdited.emit(layer["id"],drag["values"])
                self.geometryCommitted.emit()
            self.update()

    def keyPressEvent(self,event):
        if event.matches(QtGui.QKeySequence.StandardKey.Copy):
            self.copyRequested.emit(); event.accept(); return
        if event.matches(QtGui.QKeySequence.StandardKey.Paste):
            self.pasteRequested.emit(); event.accept(); return
        if self._drag and event.key() == QtCore.Qt.Key.Key_Escape:
            self.cancel_drag()
            event.accept()
            return
        super().keyPressEvent(event)

    def hideEvent(self,event):
        self.cancel_drag()
        super().hideEvent(event)

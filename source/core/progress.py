"""Progress for long operations: a badge beside the cursor, and Esc to cancel.

    with Progress(context, total=len(actions), label='Exporting') as progress:
        for index, action in enumerate(actions):
            if progress.cancel_requested:
                break
            progress.update(index, action.name)
            ...

The badge shows the overall percentage, the count out of the total
(``37%  12 / 40``), a bar and the current item. Blender's own cursor number is
kept as well. Progress blocks nest: a bake inside a batch export fills in the
batch's current item, so there is one badge and one percentage for the whole
operation.

Blocking operations need a window redraw for the status bar and cursor badge.
Throttle these redraws based on their cost.
"""
from __future__ import annotations

import os
import sys
import time
from contextlib import contextmanager

import bpy

# Seconds between forced redraws, and the share of time they may cost.
MIN_REDRAW_INTERVAL = 0.2
MAX_REDRAW_SHARE = 0.1

_stack: list['Progress'] = []

# Swappable in tests: time source and Esc detection.
clock = time.perf_counter


def _escape_pressed() -> bool:
    """True while Esc is (or since the last poll was) pressed in this Blender window.

    Blender delivers no events during a blocking operator, so on Windows this
    asks the OS directly. Elsewhere, synchronous operations can't be cancelled.
    """
    if bpy.app.background or not sys.platform.startswith('win'):
        return False
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        foreground = user32.GetForegroundWindow()
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(foreground, ctypes.byref(pid))
        if pid.value != os.getpid():
            return False
        return bool(user32.GetAsyncKeyState(0x1B) & 0x8001)
    except Exception:
        return False


escape_pressed = _escape_pressed


def _show_badge() -> bool:
    if bpy.app.background:
        return False
    try:
        from .addon_preferences import get_addon_preferences
        prefs = get_addon_preferences()
    except Exception:
        return True
    return getattr(prefs, 'show_progress_badge', True)


def finish_steps(steps):
    """Run a batch to completion for scripts and background Blender."""
    while True:
        try:
            next(steps)
        except StopIteration as done:
            return done.value


def operation_in_progress():
    return bool(_stack)


class BatchOperator:
    """Run short slices on Blender's main thread. Only yield outside context overrides."""

    def execute(self, context):
        steps = self.batch_steps(context)
        if bpy.app.background or not self.options.is_invoke or context.window is None:
            return finish_steps(steps) or {'FINISHED'}
        if _stack:
            self.report({'WARNING'}, 'Wait for the current operation to finish')
            return {'CANCELLED'}
        self._batch_steps = steps
        self._batch_timer = context.window_manager.event_timer_add(0.015, window=context.window)
        try:
            context.window_manager.modal_handler_add(self)
        except Exception:
            self.cancel(context)
            raise
        return {'RUNNING_MODAL'}

    def modal(self, context, event):
        if event.type == 'ESC' and event.value == 'PRESS':
            if _stack:
                if _stack[0].cancellable:
                    _stack[0].request_cancel()
            else:
                self.cancel(context)
                return {'CANCELLED'}
        elif event.type == 'MOUSEMOVE' and _stack:
            _stack[0].follow_mouse(event)
        elif event.type == 'TIMER':
            deadline = time.perf_counter() + 0.035
            try:
                while time.perf_counter() < deadline:
                    checkpoint = next(self._batch_steps)
                    if checkpoint is SHOW_PROGRESS:
                        break
                    # A fractional checkpoint describes the current item only.
                    if type(checkpoint) is float and _stack:
                        step = _stack[0]
                        step.done = int(step.done) + min(0.999, checkpoint)
                if _stack:
                    _Root.refresh()
            except StopIteration as done:
                self.cancel(context)
                return done.value or {'FINISHED'}
            except Exception as error:
                self.cancel(context)
                self.report({'ERROR'}, str(error))
                return {'CANCELLED'}
        return {'RUNNING_MODAL'}

    def cancel(self, context):
        if getattr(self, '_batch_timer', None) is not None:
            try:
                context.window_manager.event_timer_remove(self._batch_timer)
            finally:
                self._batch_timer = None
                self._batch_steps.close()


# Allow the first progress display to paint before expensive setup.
SHOW_PROGRESS = object()


class Progress:
    """One step of work. ``total=None`` means the caller reports fractions.

    Pass ``cancellable=True`` only where the caller checks ``cancel_requested``;
    that is what shows "Esc to stop" on the badge.
    """

    def __init__(self, context=None, total=None, label='', cancellable=False, modal=False, cursor_badge=True):
        self.cursor_badge = cursor_badge
        self.modal = modal
        self.context = context if context is not None else bpy.context
        self.total = total
        self.done = 0.0
        self.label = label
        self.item = ''
        self.cancellable = cancellable
        self.parent: Progress | None = None
        # (start, end) of a fraction-only parent that this step fills; see within().
        self.span: tuple[float, float] | None = None
        self._child_span: tuple[float, float] | None = None
        self._cancelled = False

    # -- lifetime -----------------------------------------------------------

    def __enter__(self):
        if _stack:
            self.parent = _stack[-1]
            self.span = self.parent._child_span
        else:
            _Root.begin(self.context, self.cursor_badge)
        _stack.append(self)
        if self.cancellable and self.parent is None:
            escape_pressed()  # clear a press from before the operation started
        _Root.refresh(force=True)
        return self

    def __exit__(self, *exc):
        if self not in _stack:
            return False  # already closed
        _stack.remove(self)
        if self.span is not None and self.parent is not None:
            # Hand the finished slice to the parent before it redraws, so the bar never steps back.
            self.parent.done = max(self.parent.done, self.span[1] * (self.parent.total or 1))
        if not _stack:
            _Root.end()
        else:
            _Root.refresh()
        return False

    # -- reporting ----------------------------------------------------------

    def update(self, done, item=None):
        """Mark ``done`` units finished (out of ``total``, or 0..1 without one)."""
        self.done = max(0.0, float(done))
        if item is not None:
            self.item = str(item)
        _Root.refresh()

    def set_fraction(self, fraction, item=None):
        self.update(float(fraction) * (self.total or 1), item)

    def before_item(self, index, item):
        """Paint the initial label, then stop only between complete items."""
        self.update(index, item)
        yield SHOW_PROGRESS if index == 0 else None
        return not self.cancel_requested

    @property
    def fraction(self) -> float:
        units = self.total or 1
        return max(0.0, min(1.0, self.done / units)) if units else 1.0

    @property
    def cancel_requested(self) -> bool:
        """True once the user pressed Esc. Check it between items, then stop."""
        root = self.root
        if not root.cancellable:
            return False
        if not root._cancelled and escape_pressed():
            root._cancelled = True
            _Root.refresh(force=True)
        return root._cancelled

    def request_cancel(self):
        self.root._cancelled = True
        _Root.refresh(force=True)

    def follow_mouse(self, event):
        if self.root.modal and _Root.badge:
            _Root.mouse = (event.mouse_x, event.mouse_y)
            _Root.refresh()

    @property
    def root(self) -> 'Progress':
        node = self
        while node.parent is not None:
            node = node.parent
        return node


def overall_fraction() -> float:
    """The whole operation's completion, with nested steps filling their parent's item."""
    if not _stack:
        return 0.0
    fraction = 0.0
    span = 1.0
    for index, step in enumerate(_stack):
        units = step.total or 1
        done = min(step.done, units)
        if index + 1 < len(_stack):
            child_span = _stack[index + 1].span
            if child_span is not None and not step.total:
                # The child fills the slice its parent gave it with within().
                start, end = child_span
                fraction += span * start
                span *= end - start
                continue
            # The child fills the parent's item in progress: [floor(done), floor(done)+1).
            whole = min(int(done), max(0, int(units) - 1)) if step.total else 0
            fraction += span * whole / units
            span *= 1.0 / units
        else:
            fraction += span * done / units
    return max(0.0, min(1.0, fraction))


def badge_lines() -> tuple[str, str]:
    """(headline, detail) for the badge. The count comes from the outermost counted step."""
    if not _stack:
        return '', ''
    percent = int(overall_fraction() * 100.0)
    headline = f'{percent}%'
    counted = next((step for step in _stack if step.total), None)
    if counted is not None and counted.total > 1:
        current = min(counted.total, int(counted.done) + (0 if counted.done >= counted.total else 1))
        headline += f'   {current} / {counted.total}'
    parts = []
    for step in _stack:
        if step.label and step.label not in parts:
            parts.append(step.label)
    item = next((step.item for step in reversed(_stack) if step.item), '')
    detail = ' · '.join(parts[-1:] + ([item] if item else []))
    if _stack[0]._cancelled:
        detail = 'Stopping after this item…'
    elif _stack[0].cancellable and not bpy.app.background:
        detail = (detail + '   (Esc to stop)') if detail else 'Esc to stop'
    return headline, detail


def update_current(fraction, item=None):
    """Report a 0..1 fraction on the innermost step, if any. Safe with no progress."""
    if _stack:
        _stack[-1].set_fraction(fraction, item)


@contextmanager
def within(start, end):
    """Steps started inside fill [start, end] of the innermost fraction-only step.

        update_current(0.45, 'Encoding textures')
        with within(0.45, 0.60):
            export_textures()   # reports its own 0..1

    Safe with no progress running.
    """
    step = _stack[-1] if _stack else None
    if step is None:
        yield
        return
    previous = step._child_span
    step._child_span = (float(start), float(end))
    try:
        yield
    finally:
        step._child_span = previous
        step.set_fraction(end)


# Global status regions aren't in screen.areas. Remember them on normal draws
# so a blocking operation can tag its window's bar before its first redraw.
_status_regions = {}
_registered = False


@bpy.app.handlers.persistent
def _clear_status_regions(*_args):
    _status_regions.clear()


def register():
    global _registered
    if not bpy.app.background and not _registered:
        bpy.types.STATUSBAR_HT_header.prepend(_draw_status_progress)
        if _clear_status_regions not in bpy.app.handlers.load_pre:
            bpy.app.handlers.load_pre.append(_clear_status_regions)
        _registered = True


def unregister():
    global _registered
    if not bpy.app.background:
        try:
            bpy.types.STATUSBAR_HT_header.remove(_draw_status_progress)
        except (AttributeError, ValueError, RuntimeError):
            pass
        if _clear_status_regions in bpy.app.handlers.load_pre:
            bpy.app.handlers.load_pre.remove(_clear_status_regions)
        _clear_status_regions()
        _registered = False


def _draw_status_progress(self, context):
    if context.window is None:
        return
    win_ptr = context.window.as_pointer()
    _status_regions[win_ptr] = context.region
    if not _stack or _Root.status_window is None:
        return
    try:
        target_ptr = _Root.status_window.as_pointer()
    except ReferenceError:
        _Root.status_window = None
        return
    if win_ptr != target_ptr:
        return
    step = _stack[0]
    headline, _ = badge_lines()
    row = self.layout.row(align=True)
    row.ui_units_x = 18
    row.progress(factor=overall_fraction(), type='BAR', text=f'{step.label}   {headline}')
    if step.cancellable:
        self.layout.label(text='Stopping…' if step._cancelled else 'Esc to stop')


class _Root:
    """Window-manager cursor, draw handlers and throttled redraws for the outermost step."""

    context = None
    handlers: list = []
    last_redraw = 0.0
    redraw_cost = 0.0
    region_pointer = 0
    mouse = None
    badge = False
    status_window = None

    @classmethod
    def begin(cls, context, cursor_badge=True):
        cls.context = context
        cls.last_redraw = 0.0
        cls.redraw_cost = 0.0
        cls.badge = cursor_badge and _show_badge()
        cls.status_window = getattr(context, 'window', None) if not bpy.app.background else None
        try:
            context.window_manager.progress_begin(0, 100)
        except Exception:
            pass
        if cls.badge:
            _add_draw_handlers()

    @classmethod
    def end(cls):
        context = cls.context
        if cls.status_window is not None:
            cls.redraw_status()
            cls.status_window = None
        cls.context = None
        if cls.badge:
            _remove_draw_handlers()
            _redraw_all(context)
        try:
            context.window_manager.progress_end()
        except Exception:
            pass

    @classmethod
    def redraw_status(cls):
        try:
            key = cls.status_window.as_pointer()
        except ReferenceError:
            cls.status_window = None
            return
        region = _status_regions.get(key)
        if region is not None:
            try:
                region.tag_redraw()
            except ReferenceError:
                _status_regions.pop(key, None)

    @classmethod
    def refresh(cls, force=False):
        context = cls.context
        if context is None:
            return
        try:
            context.window_manager.progress_update(overall_fraction() * 100.0)
        except Exception:
            pass
        if cls.status_window is not None:
            cls.redraw_status()
        if not cls.badge and cls.status_window is None:
            return
        now = clock()
        wait = max(MIN_REDRAW_INTERVAL, cls.redraw_cost / MAX_REDRAW_SHARE)
        if not force and now - cls.last_redraw < wait:
            return
        if _stack and _stack[0].modal:
            # The event loop will draw normally between timer ticks.
            if not cls.badge:
                return
            if force:
                _locate_cursor(context)
            _, region, _ = _cursor_region(context)
            if region is not None:
                if region.as_pointer() != cls.region_pointer:
                    _redraw_all(context)
                cls.region_pointer = region.as_pointer()
                region.tag_redraw()
            cls.last_redraw = now
            return
        _locate_cursor(context)
        started = clock()
        _redraw_cursor_region(context)
        cls.redraw_cost = clock() - started
        cls.last_redraw = clock()


# -- cursor position ----------------------------------------------------------

def _locate_cursor(context):
    """Window-space mouse position. Blender sends no events mid-operator, so ask the OS."""
    window = getattr(context, 'window', None)
    if window is None or not sys.platform.startswith('win'):
        return
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        hwnd = user32.GetActiveWindow() or user32.GetForegroundWindow()
        point = wintypes.POINT()
        user32.GetCursorPos(ctypes.byref(point))
        user32.ScreenToClient(hwnd, ctypes.byref(point))
        rect = wintypes.RECT()
        user32.GetClientRect(hwnd, ctypes.byref(rect))
        height = rect.bottom - rect.top
        if 0 <= point.x <= rect.right and 0 <= point.y <= height:
            _Root.mouse = (point.x * window.width / max(1, rect.right),
                           (height - point.y) * window.height / max(1, height))
    except Exception:
        pass


def _cursor_region(context):
    window = getattr(context, 'window', None)
    screen = getattr(window, 'screen', None) if window is not None else None
    if screen is None:
        return None, None, None
    mouse = _Root.mouse
    fallback = None
    for area in screen.areas:
        for region in area.regions:
            if region.type != 'WINDOW':
                continue
            if fallback is None or region.width * region.height > fallback[1].width * fallback[1].height:
                fallback = (area, region)
            if mouse is not None and region.x <= mouse[0] < region.x + region.width \
                    and region.y <= mouse[1] < region.y + region.height:
                return area, region, (mouse[0] - region.x, mouse[1] - region.y)
    if fallback is None:
        return None, None, None
    area, region = fallback
    return area, region, (region.width * 0.5, region.height * 0.5)


def _redraw_cursor_region(context):
    area, region, _position = _cursor_region(context)
    if region is None:
        return
    previous = _Root.region_pointer
    _Root.region_pointer = region.as_pointer()
    import contextlib
    import io
    try:
        window = context.window
        override = {'window': window, 'area': area, 'region': region}
        if window is not None:
            if getattr(window, 'scene', None) is not None:
                override['scene'] = window.scene
            if getattr(window, 'view_layer', None) is not None:
                override['view_layer'] = window.view_layer
        # redraw_timer prints its timing for every call; keep the console clean.
        with contextlib.redirect_stdout(io.StringIO()), context.temp_override(**override):
            if previous and previous != _Root.region_pointer:
                # Wipe the badge left behind in the region the cursor moved away from.
                for other in area.regions:
                    other.tag_redraw()
            # DRAW_SWAP only draws the editor, leaving the global status bar frozen.
            bpy.ops.wm.redraw_timer(type='DRAW_WIN_SWAP', iterations=1)
    except Exception:
        pass


def _redraw_all(context):
    try:
        window = getattr(context, 'window', None)
        screen = getattr(window, 'screen', None) if window is not None else None
        if screen is None:
            return
        for area in screen.areas:
            area.tag_redraw()
    except ReferenceError:
        pass


# -- drawing ------------------------------------------------------------------

_SPACES = (
    'SpaceView3D', 'SpaceDopeSheetEditor', 'SpaceGraphEditor', 'SpaceNLA',
    'SpaceNodeEditor', 'SpaceImageEditor', 'SpaceOutliner', 'SpaceProperties',
    'SpaceFileBrowser', 'SpaceTextEditor', 'SpaceSequenceEditor', 'SpaceInfo',
    'SpaceConsole', 'SpacePreferences', 'SpaceClipEditor', 'SpaceSpreadsheet',
)


def _add_draw_handlers():
    _remove_draw_handlers()
    for name in _SPACES:
        space = getattr(bpy.types, name, None)
        if space is None:
            continue
        try:
            handle = space.draw_handler_add(_draw_badge, (), 'WINDOW', 'POST_PIXEL')
        except Exception:
            continue
        _Root.handlers.append((space, handle))


def _remove_draw_handlers():
    for space, handle in _Root.handlers:
        try:
            space.draw_handler_remove(handle, 'WINDOW')
        except Exception:
            pass
    _Root.handlers = []


def _draw_badge():
    region = bpy.context.region
    if region is None or region.as_pointer() != _Root.region_pointer or not _stack:
        return
    context = _Root.context
    if context is None:
        return
    _area, target, position = _cursor_region(context)
    if target is None or target.as_pointer() != _Root.region_pointer:
        return
    headline, detail = badge_lines()
    draw_badge(position, headline, detail, overall_fraction(), (region.width, region.height))


def draw_badge(position, headline, detail, fraction, region_size):
    import blf
    import gpu
    from gpu_extras.batch import batch_for_shader

    scale = bpy.context.preferences.system.ui_scale or 1.0
    font = 0
    big, small = round(13 * scale), round(10 * scale)
    pad = 6 * scale
    blf.size(font, big)
    head_w, head_h = blf.dimensions(font, headline)
    blf.size(font, small)
    detail_w, detail_h = blf.dimensions(font, detail) if detail else (0, 0)
    bar_h = 4 * scale
    width = max(head_w, detail_w, 90 * scale) + pad * 2
    height = head_h + (detail_h + pad * 0.6 if detail else 0) + bar_h + pad * 2.6

    x = position[0] + 18 * scale
    y = position[1] - 18 * scale - height
    x = max(2, min(x, region_size[0] - width - 2))
    y = max(2, min(y, region_size[1] - height - 2))

    shader = gpu.shader.from_builtin('UNIFORM_COLOR')
    gpu.state.blend_set('ALPHA')

    def rect(x0, y0, w, h, color):
        batch = batch_for_shader(shader, 'TRIS', {
            'pos': ((x0, y0), (x0 + w, y0), (x0 + w, y0 + h), (x0, y0 + h)),
        }, indices=((0, 1, 2), (0, 2, 3)))
        shader.uniform_float('color', color)
        batch.draw(shader)

    rect(x, y, width, height, (0.08, 0.08, 0.09, 0.88))
    bar_y = y + pad
    rect(x + pad, bar_y, width - pad * 2, bar_h, (1.0, 1.0, 1.0, 0.15))
    rect(x + pad, bar_y, (width - pad * 2) * max(0.0, min(1.0, fraction)), bar_h, (0.35, 0.65, 1.0, 0.95))

    text_y = bar_y + bar_h + pad * 0.8
    if detail:
        blf.size(font, small)
        blf.color(font, 0.78, 0.78, 0.8, 1.0)
        blf.position(font, x + pad, text_y, 0)
        blf.draw(font, detail)
        text_y += detail_h + pad * 0.6
    blf.size(font, big)
    blf.color(font, 1.0, 1.0, 1.0, 1.0)
    blf.position(font, x + pad, text_y, 0)
    blf.draw(font, headline)
    gpu.state.blend_set('NONE')

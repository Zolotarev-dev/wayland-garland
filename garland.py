#!/usr/bin/env python3
import ctypes
import ctypes.util
import errno
import fcntl
import math
import os
import random
import signal
import stat
import sys
import tempfile

import cairo
import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk

try:
    from gi.repository import GLibUnix
except ImportError:
    GLibUnix = None

# GtkLayerShell импортируется в main() только после проверки Wayland.
GtkLayerShell = None

COLORS = [
    (1.0, 0.22, 0.25),  # красный
    (0.20, 0.90, 0.45), # зелёный
    (1.0, 0.80, 0.15),  # тёплый жёлтый
    (0.25, 0.65, 1.0),  # синий
    (0.95, 0.35, 0.90), # маджента
]

WIRE_SPAN = 230.0
WIRE_STEP = 4
WIRE_BASE_Y = 4.0
WIRE_SAG = 16.0
MAX_GLOW_RADIUS = 23.0
GLOW_PADDING = 2
GLOW_SPRITE_CENTER = MAX_GLOW_RADIUS + GLOW_PADDING

WINDOW_HEIGHT = 52
BULB_SPACING = 46
FRAME_INTERVAL_MS = 33  # ~30 FPS
PHASE_STEP = 0.65
TIME_STEP = 0.06
FLASH_DECAY = 0.08
FLASH_PROBABILITY = 0.004
WAVE_BASE = 0.55
WAVE_AMPLITUDE = 0.45
GLOW_BASE_RADIUS = 16.0
GLOW_RADIUS_RANGE = 7.0
FLASH_INTENSITY = 0.85


def _env_int(name, default, minimum=None, maximum=None):
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw.strip(), 10)
    except ValueError:
        print(
            f"garland: ignoring invalid {name}={raw!r}, using {default}",
            file=sys.stderr,
        )
        return default
    if (minimum is not None and value < minimum) or (
        maximum is not None and value > maximum
    ):
        print(
            f"garland: ignoring out-of-range {name}={raw!r}, using {default}",
            file=sys.stderr,
        )
        return default
    return value


# Отступ сверху под высоту Waybar (можно переопределить через GARLAND_TOP_MARGIN)
TOP_MARGIN = _env_int("GARLAND_TOP_MARGIN", 28, minimum=0, maximum=1000)

# Имена файлов состояния в приватном runtime-каталоге (общие с toggle-garland).
RUNTIME_FALLBACK_PREFIX = "garland"
INSTANCE_LOCK_NAME = "garland.lock"
PID_FILE_NAME = "garland.pid"

# Wayland protocol constants (wayland-client-protocol.h / wayland-util.h).
# wl_proxy_marshal_flags() принимает opcode запроса, версию интерфейса и flags.
WL_COMPOSITOR_CREATE_REGION_OPCODE = 1  # wl_compositor.create_region (v1)
WL_SURFACE_SET_INPUT_REGION_OPCODE = 5  # wl_surface.set_input_region (v1)
WL_SURFACE_COMMIT_OPCODE = 6            # wl_surface.commit (v1)
WL_REGION_DESTROY_OPCODE = 0            # wl_region.destroy (v1)
WL_REGION_VERSION = 1
WL_MARSHAL_FLAG_DESTROY = 0x1  # WL_MARSHAL_FLAG_DESTROY: уничтожить proxy после запроса


def _wayland_interface_address(wl, symbol_name):
    """Возвращает адрес экспортируемой структуры wl_interface.

    libwayland-client экспортирует wl_region_interface как data symbol;
    ctypes.CDLL.__getattr__ резолвит его через dlsym, а cast в c_void_p даёт
    адрес самой структуры (а не значение её первого поля).
    """
    try:
        symbol = getattr(wl, symbol_name)
    except AttributeError as exc:
        raise RuntimeError(f"{symbol_name} is unavailable: {exc}") from exc
    try:
        address = ctypes.cast(symbol, ctypes.c_void_p).value
    except (ctypes.ArgumentError, TypeError) as exc:
        raise RuntimeError(f"cannot resolve {symbol_name}: {exc}") from exc
    if not address:
        raise RuntimeError(f"{symbol_name} resolved to NULL")
    return address


def _gpointer(obj):
    """Возвращает нативный указатель из PyGObject capsule или падает явно."""
    capsule = getattr(obj, "__gpointer__", None)
    if capsule is None:
        raise RuntimeError(f"{type(obj).__name__} has no __gpointer__ capsule")
    try:
        get_pointer = ctypes.pythonapi.PyCapsule_GetPointer
        get_pointer.restype = ctypes.c_void_p
        get_pointer.argtypes = [ctypes.py_object, ctypes.c_char_p]
        pointer = get_pointer(capsule, None)
    except Exception as exc:
        raise RuntimeError(
            f"invalid __gpointer__ capsule for {type(obj).__name__}: {exc}"
        ) from exc
    if not pointer:
        raise RuntimeError(
            f"__gpointer__ capsule for {type(obj).__name__} contains NULL"
        )
    return pointer


def _load_library(soname):
    candidates = []
    found = ctypes.util.find_library(soname)
    if found:
        candidates.append(found)
    fallback = f"lib{soname}.so.0"
    if fallback not in candidates:
        candidates.append(fallback)
    errors = []
    for name in candidates:
        try:
            return ctypes.CDLL(name)
        except OSError as exc:
            errors.append(f"{name}: {exc}")
    raise RuntimeError(
        f"required library {soname!r} is unavailable ({'; '.join(errors)})"
    )


def _set_wayland_empty_input_region(gdk_window):
    """Задаёт пустую input-область напрямую через libwayland-client.

    GDK на Wayland для пустого cairo.Region() передаёт wl_surface.set_input_region(NULL),
    что по протоколу означает «всё окно принимает ввод». Поэтому создаём настоящий
    пустой wl_region и ставим его сами.
    """
    if gdk_window is None:
        raise RuntimeError("GDK window is unavailable")
    display = gdk_window.get_display()
    if display is None:
        raise RuntimeError("GDK display is unavailable")
    display_gtype = getattr(display, "__gtype__", None)
    display_type_name = getattr(display_gtype, "name", type(display).__name__)
    if "Wayland" not in display_type_name:
        raise RuntimeError(f"not a Wayland GDK display: {display_type_name}")

    wl = _load_library("wayland-client")
    gdk = _load_library("gdk-3")

    try:
        gdk.gdk_wayland_window_get_wl_surface.argtypes = [ctypes.c_void_p]
        gdk.gdk_wayland_window_get_wl_surface.restype = ctypes.c_void_p
        gdk.gdk_wayland_display_get_wl_compositor.argtypes = [ctypes.c_void_p]
        gdk.gdk_wayland_display_get_wl_compositor.restype = ctypes.c_void_p
    except AttributeError as exc:
        raise RuntimeError(f"gdk-3 lacks Wayland helpers: {exc}") from exc

    surface = gdk.gdk_wayland_window_get_wl_surface(_gpointer(gdk_window))
    compositor = gdk.gdk_wayland_display_get_wl_compositor(_gpointer(display))
    if not surface or not compositor:
        raise RuntimeError("Wayland surface or compositor is unavailable")

    wl.wl_proxy_get_version.argtypes = [ctypes.c_void_p]
    wl.wl_proxy_get_version.restype = ctypes.c_uint32
    wl.wl_proxy_marshal_flags.restype = ctypes.c_void_p

    region_iface = _wayland_interface_address(wl, "wl_region_interface")

    def marshal(proxy, opcode, interface, version, flags, *args):
        return wl.wl_proxy_marshal_flags(
            ctypes.c_void_p(proxy),
            ctypes.c_uint32(opcode),
            ctypes.c_void_p(interface) if interface else None,
            ctypes.c_uint32(version),
            ctypes.c_uint32(flags),
            *args,
        )

    comp_version = wl.wl_proxy_get_version(ctypes.c_void_p(compositor))
    surface_version = wl.wl_proxy_get_version(ctypes.c_void_p(surface))

    # wl_compositor.create_region() -> новый пустой wl_region
    region = marshal(
        compositor, WL_COMPOSITOR_CREATE_REGION_OPCODE, region_iface,
        comp_version, 0, ctypes.c_void_p(None),
    )
    if not region:
        raise RuntimeError("Failed to create wl_region")
    try:
        # wl_surface.set_input_region(region), wl_surface.commit()
        marshal(
            surface, WL_SURFACE_SET_INPUT_REGION_OPCODE, None,
            surface_version, 0, ctypes.c_void_p(region),
        )
        marshal(surface, WL_SURFACE_COMMIT_OPCODE, None, surface_version, 0)
    finally:
        # wl_region.destroy() с флагом destroy proxy; также выполняется при ошибке.
        marshal(
            region, WL_REGION_DESTROY_OPCODE, None,
            WL_REGION_VERSION, WL_MARSHAL_FLAG_DESTROY,
        )


def _validate_private_dir(path):
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if not stat.S_ISDIR(st.st_mode):
        return False
    if st.st_uid != os.getuid():
        return False
    if st.st_mode & 0o077:
        return False
    if (st.st_mode & 0o700) != 0o700:
        return False
    return True


def _runtime_dir():
    """Приватный каталог состояния: $XDG_RUNTIME_DIR или безопасный fallback."""
    xdg = os.environ.get("XDG_RUNTIME_DIR", "")
    if (
        xdg
        and os.path.isabs(xdg)
        and _validate_private_dir(xdg)
        and os.access(xdg, os.W_OK | os.X_OK)
    ):
        return xdg

    base = os.environ.get("TMPDIR") or "/tmp"
    if not os.path.isabs(base) or not os.path.isdir(base):
        base = "/tmp"
    path = os.path.join(base, f"{RUNTIME_FALLBACK_PREFIX}-{os.getuid()}")
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            pass
        else:
            os.chmod(path, 0o700)
        try:
            st = os.lstat(path)
        except OSError as exc:
            raise RuntimeError(f"cannot create runtime directory {path}: {exc}") from exc
    except OSError as exc:
        raise RuntimeError(f"cannot inspect runtime directory {path}: {exc}") from exc

    if not stat.S_ISDIR(st.st_mode):
        raise RuntimeError(f"runtime path is not a directory: {path}")
    if st.st_uid != os.getuid():
        raise RuntimeError(f"runtime directory is owned by another user: {path}")
    if not _validate_private_dir(path):
        try:
            os.chmod(path, 0o700)
        except OSError as exc:
            raise RuntimeError(f"cannot secure runtime directory {path}: {exc}") from exc
    if not _validate_private_dir(path):
        raise RuntimeError(f"runtime directory is not private: {path}")
    return path


def _acquire_instance_lock(runtime_dir):
    lock_path = os.path.join(runtime_dir, INSTANCE_LOCK_NAME)
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        raise RuntimeError(f"cannot open instance lock {lock_path}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            raise RuntimeError(f"unsafe instance lock file: {lock_path}")
        # Всегда 0600: при restrictive umask новый файл мог создаться 0400,
        # из-за чего следующий os.open(O_RDWR) получил бы EACCES.
        os.fchmod(fd, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return None
    except BaseException:
        os.close(fd)
        raise
    return fd


def _write_pid_file(runtime_dir, pid):
    path = os.path.join(runtime_dir, PID_FILE_NAME)
    if os.path.islink(path):
        raise RuntimeError(f"refusing symlinked pid file: {path}")
    fd, tmp = tempfile.mkstemp(prefix=".garland.pid.", dir=runtime_dir)
    try:
        os.fchmod(fd, 0o600)
        data = f"{pid}\n".encode("ascii")
        written = 0
        while written < len(data):
            written += os.write(fd, data[written:])
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(tmp, path)
    finally:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def _remove_pid_file(runtime_dir, pid):
    path = os.path.join(runtime_dir, PID_FILE_NAME)
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            print(f"garland: refusing symlinked pid file: {path}", file=sys.stderr)
        else:
            print(f"garland: cannot open pid file {path}: {exc}", file=sys.stderr)
        return
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            return
        data = b""
        while len(data) < 64:
            chunk = os.read(fd, 64 - len(data))
            if not chunk:
                break
            data += chunk
        try:
            content = data.decode("ascii").strip()
        except UnicodeDecodeError:
            return
        if content != str(pid):
            return
        try:
            current = os.lstat(path)
        except FileNotFoundError:
            return
        if (
            not stat.S_ISREG(current.st_mode)
            or current.st_dev != st.st_dev
            or current.st_ino != st.st_ino
        ):
            return
        os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        print(f"garland: cannot remove pid file {path}: {exc}", file=sys.stderr)
    finally:
        os.close(fd)


def _add_unix_signal(signum, callback):
    if GLibUnix is not None:
        return GLibUnix.signal_add(GLib.PRIORITY_DEFAULT, signum, callback, None)
    return GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signum, callback, None)


class GarlandWindow(Gtk.Window):
    def __init__(self):
        super().__init__()
        self._quitting = False
        self._fatal = False
        self._timeout_id = None
        self._main_loop_running = False

        GtkLayerShell.init_for_window(self)
        GtkLayerShell.set_layer(self, GtkLayerShell.Layer.TOP)
        GtkLayerShell.set_anchor(self, GtkLayerShell.Edge.TOP, True)
        GtkLayerShell.set_anchor(self, GtkLayerShell.Edge.LEFT, True)
        GtkLayerShell.set_anchor(self, GtkLayerShell.Edge.RIGHT, True)
        GtkLayerShell.set_margin(self, GtkLayerShell.Edge.TOP, TOP_MARGIN)
        GtkLayerShell.set_exclusive_zone(self, -1)
        GtkLayerShell.set_keyboard_mode(self, GtkLayerShell.KeyboardMode.NONE)

        self.set_app_paintable(True)
        self.set_accept_focus(False)
        self.set_focus_on_map(False)
        screen = self.get_screen()
        visual = screen.get_rgba_visual()
        if visual:
            self.set_visual(visual)

        self.height_px = WINDOW_HEIGHT
        self.set_size_request(-1, self.height_px)

        self.bulbs = []
        self.t = 0.0
        self._width = 0
        self._height = 0
        self._static_surface = None
        self._glow_patterns = self._build_glow_patterns()

        self.connect("draw", self.on_draw)
        self.connect("map-event", self.on_map_event)
        self.connect("destroy", self.on_destroy)
        self._timeout_id = GLib.timeout_add(FRAME_INTERVAL_MS, self.on_tick)

    def _build_glow_patterns(self):
        # Спрайты свечения рисуем один раз при старте: в кадре остаётся
        # только масштабирование и блит с нужной прозрачностью.
        size = int(math.ceil(GLOW_SPRITE_CENTER * 2))
        patterns = {}
        self._glow_surfaces = []
        for color in COLORS:
            r, g, b = color
            surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, size, size)
            c = cairo.Context(surf)
            grad = cairo.RadialGradient(
                GLOW_SPRITE_CENTER, GLOW_SPRITE_CENTER, 1.0,
                GLOW_SPRITE_CENTER, GLOW_SPRITE_CENTER, MAX_GLOW_RADIUS,
            )
            grad.add_color_stop_rgba(0.0, r, g, b, 0.55)
            grad.add_color_stop_rgba(0.45, r, g, b, 0.20)
            grad.add_color_stop_rgba(1.0, r, g, b, 0.0)
            c.set_source(grad)
            c.arc(GLOW_SPRITE_CENTER, GLOW_SPRITE_CENTER, MAX_GLOW_RADIUS, 0, 2 * math.pi)
            c.fill()
            surf.flush()
            pattern = cairo.SurfacePattern(surf)
            # Центр спрайта (CENTER, CENTER) должен попадать в (0, 0) user space
            pattern.set_matrix(cairo.Matrix(x0=GLOW_SPRITE_CENTER, y0=GLOW_SPRITE_CENTER))
            pattern.set_filter(cairo.FILTER_BILINEAR)
            pattern.set_extend(cairo.EXTEND_NONE)
            patterns[color] = pattern
            self._glow_surfaces.append(surf)
        return patterns

    def _abort(self, message):
        print(f"garland: {message}", file=sys.stderr)
        self._fatal = True
        self._quitting = True
        self.destroy()

    def _cancel_timeout(self):
        if self._timeout_id is not None:
            GLib.source_remove(self._timeout_id)
            self._timeout_id = None

    def _request_quit(self):
        if self._quitting:
            return
        self._quitting = True
        self.destroy()

    def on_destroy(self, widget):
        self._cancel_timeout()
        if self._main_loop_running:
            Gtk.main_quit()

    def _apply_click_through(self, widget=None):
        if self._quitting:
            return False
        gdk_window = self.get_window()
        if gdk_window is None:
            self._abort("click-through setup failed: GDK window is unavailable")
            return False
        window_type = type(gdk_window).__name__
        if "Wayland" not in window_type:
            self._abort(
                f"click-through setup failed: unsupported GDK window type "
                f"{window_type!r} (Wayland required)"
            )
            return False
        try:
            _set_wayland_empty_input_region(gdk_window)
        except Exception as exc:
            self._abort(f"failed to set Wayland input region: {exc}")
            return False
        return False

    def on_map_event(self, widget, event):
        # GDK при первом маппинге окна отправляет set_input_region(NULL),
        # поэтому применяем пустую область следующим idle-шагом, уже после коммита.
        GLib.idle_add(self._apply_click_through)
        return False

    def init_bulbs(self, width):
        self.bulbs = []
        if width <= 0:
            return
        count = max(2, int(width // BULB_SPACING))
        for i in range(count):
            x = (i + 0.5) * (width / count)
            self.bulbs.append({
                "x": x,
                "y": self.get_wire_y(x),
                "color": COLORS[i % len(COLORS)],
                "phase": i * PHASE_STEP,
                "flash": 0.0,
            })

    def get_wire_y(self, x, span=WIRE_SPAN, sag=WIRE_SAG):
        # Плавное провисание провода арками между креплениями
        local = (x % span) / span
        return WIRE_BASE_Y + sag * math.sin(math.pi * local)

    def _rebuild_scene(self, width, height):
        if width <= 0 or height <= 0:
            self._width = 0
            self._height = 0
            self.bulbs = []
            self._static_surface = None
            return
        self._width = width
        self._height = height
        self.init_bulbs(width)

        # Провод статичен: рисуем его один раз в отдельную поверхность.
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, width, height)
        cr = cairo.Context(surface)
        cr.set_source_rgba(0.08, 0.09, 0.11, 0.92)
        cr.set_line_width(1.8)

        # Шаг 4px не делит span=230, поэтому отдельно добавляем точки стыков арок.
        xs = set(range(0, width + WIRE_STEP, WIRE_STEP))
        k = 1
        while k * WIRE_SPAN < width + WIRE_STEP:
            xs.add(k * WIRE_SPAN)
            k += 1
        points = sorted(xs)
        cr.move_to(points[0], self.get_wire_y(points[0]))
        for x in points[1:]:
            cr.line_to(x, self.get_wire_y(x))
        cr.stroke()

        surface.flush()
        self._static_surface = surface

    def on_tick(self):
        if self._quitting:
            return False
        self.t += TIME_STEP
        for b in self.bulbs:
            if b["flash"] > 0:
                b["flash"] = max(0.0, b["flash"] - FLASH_DECAY)
            elif random.random() < FLASH_PROBABILITY:  # редкие случайные вспышки
                b["flash"] = 1.0
        self.queue_draw()
        return True

    def on_draw(self, widget, cr):
        width = widget.get_allocated_width()
        height = widget.get_allocated_height()
        if width <= 0 or height <= 0:
            return False
        if width != self._width or height != self._height or not self.bulbs:
            self._rebuild_scene(width, height)
        if self._static_surface is None:
            return False

        # Один блит: очистка окна + статичный провод
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_surface(self._static_surface, 0, 0)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)

        two_pi = 2 * math.pi
        for b in self.bulbs:
            x = b["x"]
            y = b["y"]
            r, g, bl = b["color"]

            wave = WAVE_BASE + WAVE_AMPLITUDE * math.sin(self.t + b["phase"])
            intensity = min(1.0, wave + b["flash"] * FLASH_INTENSITY)
            glow_radius = GLOW_BASE_RADIUS + GLOW_RADIUS_RANGE * intensity

            # Патрон
            cr.set_source_rgba(0.12, 0.12, 0.14, 0.95)
            cr.rectangle(x - 2.2, y - 1.0, 4.4, 4.5)
            cr.fill()

            # Мягкое ореольное свечение из заранее подготовленного спрайта
            scale = glow_radius / MAX_GLOW_RADIUS
            cr.save()
            cr.translate(x, y + 6.0)
            cr.scale(scale, scale)
            cr.rectangle(
                -GLOW_SPRITE_CENTER, -GLOW_SPRITE_CENTER,
                GLOW_SPRITE_CENTER * 2, GLOW_SPRITE_CENTER * 2,
            )
            cr.clip()
            cr.set_source(self._glow_patterns[b["color"]])
            cr.paint_with_alpha(intensity)
            cr.restore()

            # Сама колба лампочки
            cr.set_source_rgba(
                min(1.0, r + 0.35 * intensity),
                min(1.0, g + 0.35 * intensity),
                min(1.0, bl + 0.35 * intensity),
                0.45 + 0.55 * intensity,
            )
            cr.arc(x, y + 6.0, 3.3, 0, two_pi)
            cr.fill()
        return False


def _check_wayland_environment():
    backend = os.environ.get("GDK_BACKEND", "")
    tokens = [part.strip().lower() for part in backend.split(",") if part.strip()]
    if tokens and "wayland" not in tokens:
        raise RuntimeError(
            f"garland requires Wayland: GDK_BACKEND={backend!r} does not include wayland"
        )
    if not os.environ.get("WAYLAND_DISPLAY"):
        raise RuntimeError("garland requires Wayland: WAYLAND_DISPLAY is not set")


def _check_gdk_wayland_display():
    display = Gdk.Display.get_default()
    if display is None:
        raise RuntimeError("cannot open GDK display; Wayland display is unavailable")
    gtype = getattr(display, "__gtype__", None)
    type_name = getattr(gtype, "name", type(display).__name__)
    if "Wayland" not in type_name:
        raise RuntimeError(f"garland requires a Wayland GDK display, got {type_name}")


def _import_layer_shell():
    try:
        gi.require_version("GtkLayerShell", "0.1")
        from gi.repository import GtkLayerShell as layer_shell
    except Exception as exc:
        raise RuntimeError(f"GtkLayerShell is unavailable: {exc}") from exc
    return layer_shell


def main():
    global GtkLayerShell
    try:
        _check_wayland_environment()
        _check_gdk_wayland_display()
        GtkLayerShell = _import_layer_shell()
    except RuntimeError as exc:
        print(f"garland: {exc}", file=sys.stderr)
        return 2

    state = {"window": None, "quit_requested": False}

    def _on_signal(_user_data):
        state["quit_requested"] = True
        win = state["window"]
        if win is not None:
            win._request_quit()
        return GLib.SOURCE_REMOVE

    # Обработчики ставим до записи pid, чтобы ранний SIGTERM/SIGINT не оставил
    # pid-файл без штатной очистки (сигналы обрабатываются в контексте GLib).
    _add_unix_signal(signal.SIGTERM, _on_signal)
    _add_unix_signal(signal.SIGINT, _on_signal)

    lock_fd = None
    runtime_dir = None
    pid = os.getpid()
    try:
        try:
            runtime_dir = _runtime_dir()
            lock_fd = _acquire_instance_lock(runtime_dir)
        except (OSError, RuntimeError) as exc:
            print(f"garland: cannot initialize instance lock: {exc}", file=sys.stderr)
            return 1
        if lock_fd is None:
            print("garland: another instance is already running", file=sys.stderr)
            return 1
        try:
            _write_pid_file(runtime_dir, pid)
        except (OSError, RuntimeError) as exc:
            print(f"garland: cannot write pid file: {exc}", file=sys.stderr)
            return 1

        win = None
        try:
            win = GarlandWindow()
            state["window"] = win
            if not state["quit_requested"]:
                win.show_all()
            if not state["quit_requested"]:
                win._main_loop_running = True
                Gtk.main()
                win._main_loop_running = False
            else:
                win._cancel_timeout()
        except KeyboardInterrupt:
            return 0
        except Exception as exc:
            print(f"garland: fatal error: {exc}", file=sys.stderr)
            return 1
        finally:
            state["window"] = None
            _remove_pid_file(runtime_dir, pid)
        return 3 if win is not None and win._fatal else 0
    finally:
        if lock_fd is not None:
            try:
                os.close(lock_fd)
            except OSError:
                pass


if __name__ == "__main__":
    sys.exit(main())

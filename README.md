# wayland-garland

[🇷🇺 Русская версия](README.ru.md)

A lightweight desktop holiday garland overlay for Wayland (`GtkLayerShell` + Cairo + Python). It sits at the top of the screen, renders at ~30 FPS, and lets mouse clicks pass straight through.

![preview](preview.gif)

## Tested Environment

- **OS:** openSUSE Tumbleweed
- **Compositor:** Niri
- **Bar:** Waybar (alongside the overlay)
- **Other setups:** Not tested on other distros, compositors, or X11. Wayland is required.

## Dependencies

- Python 3
- GTK 3 & PyGObject (`python3-gobject` / `python-gobject`)
- `gtk-layer-shell` (with GObject introspection typelib)
- Cairo (`pycairo`)
- `libwayland-client` (already pulled in by GTK 3 on Wayland; accessed via built-in `ctypes`, no extra pip packages needed)

**Example installation:**

- **openSUSE Tumbleweed:** `sudo zypper install python3-gobject gtk3 gtk-layer-shell typelib-1_0-GtkLayerShell-0_1 python3-cairo`
- **Arch Linux:** `sudo pacman -S python-gobject gtk3 gtk-layer-shell python-cairo`

*(Package names may vary slightly on other distributions.)*

## Installation & Setup

1. Copy both scripts to `~/.local/bin/` and make them executable:

```bash
cp garland.py toggle-garland ~/.local/bin/
chmod +x ~/.local/bin/garland.py ~/.local/bin/toggle-garland
```

2. Add autostart and a toggle keybind to `~/.config/niri/config.kdl`:

```kdl
// Autostart with the session
spawn-at-startup "sh" "-c" "~/.local/bin/garland.py"

// Toggle on/off with Mod+G
binds {
    Mod+G { spawn "sh" "-c" "~/.local/bin/toggle-garland"; }
}
```

3. Optional: adjust the top offset for your bar height with `GARLAND_TOP_MARGIN` (default: `28`):

```kdl
spawn-at-startup "sh" "-c" "GARLAND_TOP_MARGIN=32 ~/.local/bin/garland.py"
```

## Performance (Before vs After)

The very first private version (never pushed to Git) recalculated a software `cairo.RadialGradient` for every bulb on every frame and redrew the static wire path 30 times a second. On an `i3-10100F` (1920×1080), that burned **~13–21% of a single CPU thread** (around 13 minutes of CPU time per hour in the background).

After caching the static wire into a `cairo.ImageSurface` (blitted with `OPERATOR_SOURCE` to clear and draw in one pass) and pre-rendering glow sprites per color (scaled and drawn with `paint_with_alpha`), CPU usage dropped by nearly **3×** at the same ~30 FPS.

**120-second A/B benchmark (`i3-10100F`, 1920×1080):**

```text
# Command
/usr/bin/time -f 'CPU=%P user=%U sys=%S wall=%e' timeout 120 python3 <script>

# Initial unoptimized version
CPU=13% user=15.50 sys=0.77 wall=120.00

# Current optimized version
CPU=4% user=4.92 sys=0.76 wall=120.00
```

*(Note: `ps` / `time` report CPU percentage relative to a single thread, not the entire multi-core CPU.)*

## Technical Notes

- **Click-through fix on GTK3 + Wayland:** Under Wayland, GDK3 translates an empty `cairo.Region()` into `wl_surface.set_input_region(nil)`. Per the Wayland protocol, `nil` means *accept input on the entire surface*, breaking click-through. This script works around it by using `ctypes` with the already-loaded `libwayland-client` to create a genuine empty `wl_region` and commit it after the window is mapped.
- **Wire joints & resize:** Exact arch joint points (multiples of `span=230`) are included in the polyline so corners aren't clipped, and the surface cache rebuilds whenever actual `width`/`height` changes.

## Known Limitations & Design Choices

- **Why Python instead of C/Rust:** This could easily be written in C or Rust for even lower overhead, but Python was chosen intentionally for convenience — both for the author and for users. Anyone can open `garland.py` and quickly tweak FPS, colors, spacing, or animation constants without recompiling anything.
- The animation loop keeps ticking in the background even when a fullscreen window covers the overlay (no occlusion/fullscreen auto-pause yet).
- Rendering is still CPU-based (Cairo) rather than GPU-accelerated; performance on 4K/HiDPI displays or older laptops hasn't been benchmarked.

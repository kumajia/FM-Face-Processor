"""Crisp text on scaled displays (125%, 200% ...): tell Windows the app draws at the real resolution, then
enlarge everything Tk measures in pixels. At 100% nothing changes."""
import atexit, ctypes, re, shutil, sys, tempfile, tkinter as tk
from pathlib import Path
SCALE = 1.0
_KEYS = {"padx", "pady", "ipadx", "ipady", "padding", "length"}


def px(n):
    return int(round(n * SCALE))


def _value(v):
    if isinstance(v, (tuple, list)):
        return tuple(_value(x) for x in v)
    return px(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else v


def enable():
    """Call before the first Tk window. Safe to call again; any failure leaves the old behaviour."""
    global SCALE
    if sys.platform != "win32" or getattr(enable, "done", False):
        return
    enable.done = True
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)      # system DPI; fails if already set, which is fine
        aware = ctypes.c_int(0)
        ctypes.windll.shcore.GetProcessDpiAwareness(None, ctypes.byref(aware))
        if aware.value:
            SCALE = max(1.0, ctypes.windll.user32.GetDpiForSystem() / 96.0)
    except Exception:  # noqa: BLE001
        return
    if SCALE > 1.0:
        _patch_tk()


def _patch_tk():
    options, create = tk.Misc._options, tk.Canvas._create

    def scaled_options(self, cnf, kw=None):
        cnf = tk._cnfmerge((cnf, kw)) if kw else tk._cnfmerge(cnf)
        return options(self, {k: _value(v) if k in _KEYS else v for k, v in cnf.items()})

    def scaled_create(self, item, args, kw):
        if item != "window":
            kw = {k: _value(v) if k in ("width", "dash") else v for k, v in kw.items()}
        return create(self, item, args, kw)
    tk.Misc._options, tk.Canvas._create = scaled_options, scaled_create


def scale_size(size, up=True):
    """'720x800' (saved at 100%) -> window size on this display, and back."""
    f = SCALE if up else 1 / SCALE
    return "x".join(str(int(round(int(n) * f))) for n in size.split("x"))


def scale_theme(sv_ttk):
    """Use an enlarged copy of the sv_ttk theme (its pictures, borders and fonts are fixed pixel sizes)."""
    if SCALE <= 1.0 or getattr(scale_theme, "done", False):
        return
    scale_theme.done = True
    try:
        from PIL import Image
        src = Path(sv_ttk.TCL_THEME_FILE_PATH).parent
        root = Path(tempfile.mkdtemp(prefix="ffp_theme_")); atexit.register(shutil.rmtree, root, True)
        (root / "theme").mkdir()
        num = lambda m: m.group(1) + re.sub(r"\d+", lambda d: str(px(int(d.group()))), m.group(2))
        s = (src / "sv.tcl").read_text(encoding="utf-8")
        (root / "sv.tcl").write_text(re.sub(r"(-size -)(\d+)", num, s), encoding="utf-8")
        for mode in ("dark", "light"):
            s = (src / f"theme/{mode}.tcl").read_text(encoding="utf-8")
            s = re.sub(r"(-(?:padding|border|width|height)\s+)(\{[\d ]+\}|\d+)", num, s)
            (root / f"theme/{mode}.tcl").write_text(s, encoding="utf-8")
            info = re.findall(r"^\s+(\S+) (\d+) (\d+) (\d+) (\d+) \\$", (src / f"theme/sprites_{mode}.tcl").read_text(encoding="utf-8"), re.M)
            sheet = Image.open(src / f"theme/spritesheet_{mode}.png").convert("RGBA").convert("RGBa")
            parts, y = [], 0
            for name, *box in info:
                x0, y0, w, h = map(int, box)
                im = sheet.crop((x0, y0, x0 + w, y0 + h)).resize((max(1, px(w)), max(1, px(h))), Image.BICUBIC)
                parts.append((name, y, im)); y += im.height
            out = Image.new("RGBa", (max(im.width for _, _, im in parts), y))
            for _, top, im in parts:
                out.paste(im, (0, top))
            out.convert("RGBA").save(root / f"theme/spritesheet_{mode}.png")
            (root / f"theme/sprites_{mode}.tcl").write_text("set ::spriteinfo [list \\\n" + "".join(
                f"  {n} 0 {top} {im.width} {im.height} \\\n" for n, top, im in parts) + "]\n", encoding="utf-8")
        sv_ttk.TCL_THEME_FILE_PATH = root / "sv.tcl"
    except Exception:  # noqa: BLE001
        pass        # the normal theme still works, only with smaller controls

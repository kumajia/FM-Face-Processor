"""Low-memory hair cutout: whole image once, then the enlarged head once more, with birefnet-portrait."""
MODEL = "birefnet-portrait-hair"
BASE = "birefnet-portrait"


def base(model_name):
    return BASE if model_name == MODEL else model_name


def head_box(face_box, size):
    """Square around the head (hair included), clipped to the image. None if there is no usable face."""
    if face_box is None:
        return None
    x, y, w, h = (float(v) for v in face_box[:4])
    side = 2.3 * max(w, h)
    cx, cy = x + w / 2, y + h * 0.38
    box = (int(max(0, cx - side / 2)), int(max(0, cy - side / 2)),
           int(min(size[0], cx + side / 2)), int(min(size[1], cy + side / 2)))
    return box if box[2] - box[0] >= 32 and box[3] - box[1] >= 32 else None


def _mask(session, image):
    import numpy as np
    return np.asarray(session.predict(image)[0].convert("L"), dtype=np.float32) / 255.0


def estimate_alpha(image, session, face_box=None):
    import numpy as np
    rgb = image.convert("RGB")
    alpha = _mask(session, rgb).copy()
    box = head_box(face_box, rgb.size)
    if box is None:
        return alpha
    x0, y0, x1, y1 = box
    head = _mask(session, rgb.crop(box))
    # Blend into the whole-image mask, except along sides that are image borders.
    weight = np.ones(head.shape, np.float32)
    n = max(2, int(min(head.shape) * 0.06))
    ramp = np.linspace(0, 1, n, dtype=np.float32)
    if x0 > 0:
        weight[:, :n] *= ramp
    if x1 < rgb.width:
        weight[:, -n:] *= ramp[::-1]
    if y0 > 0:
        weight[:n] *= ramp[:, None]
    if y1 < rgb.height:
        weight[-n:] *= ramp[::-1, None]
    alpha[y0:y1, x0:x1] = head * weight + alpha[y0:y1, x0:x1] * (1 - weight)
    return alpha


def find_strands(rgb, alpha, limit=None):
    """(alpha of thin hairs the model missed, 0-1 how close hair and background colours are).

    Only for plain backgrounds; zeros otherwise.
    rgb and alpha are the reduced head picture. A hair is a thin line that differs from the
    smooth background, lies near the head and is connected to it. limit = last row (the chin).
    """
    import cv2
    import numpy as np
    none = np.zeros(alpha.shape, np.float32), 0.0
    rgb = rgb.astype(np.float32)
    side = max(alpha.shape)
    head = (alpha > 0.5).astype(np.uint8)
    clear = cv2.dilate((alpha > 0.04).astype(np.uint8), np.ones((7, 7), np.uint8)) == 0
    if clear.mean() < 0.05 or not head.any():
        return none
    sigma = side / 40
    def smooth(mask):
        weight = cv2.GaussianBlur(mask.astype(np.float32), (0, 0), sigma)
        total = cv2.GaussianBlur(rgb * mask[..., None], (0, 0), sigma)
        return total / np.maximum(weight, 1e-4)[..., None], weight
    plate, _ = smooth(clear)
    diff = np.abs(rgb - plate).max(axis=2)
    plate, weight = smooth(clear & (diff < 0.05))
    diff = np.linalg.norm(rgb - plate, axis=2)
    near = cv2.distanceTransform(1 - head, cv2.DIST_L2, 5) < side * 0.11
    far = clear & ~near
    if far.sum() < 500 or np.percentile(diff[far], 95) > 0.045:
        return none   # patterned background: a thin line may be anything
    thin = diff - cv2.morphologyEx(diff, cv2.MORPH_OPEN, np.ones((9, 9), np.uint8))
    level = max(0.05, 3 * float(np.percentile(diff[far], 90)))
    zone = near & (weight > 0.02)
    if limit is not None:
        zone[max(0, int(limit)):] = False
    lines = zone & (thin > level)
    # Only lines that reach the head (gaps of a few pixels allowed). A seam in the wall does not.
    solid = alpha > 0.5
    joined = cv2.morphologyEx((lines | solid).astype(np.uint8), cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    _, labels = cv2.connectedComponents(joined, connectivity=8)
    keep = np.zeros(labels.max() + 1, bool)
    keep[np.unique(labels[solid])] = True
    keep[0] = False
    lines &= keep[labels]
    if lines.sum() < 20:
        return none
    new = lines & (alpha < 0.3)
    if new.sum() < 20:
        return none
    # Opacity = distance from the background colour, relative to the hair colour nearby.
    opaque = (alpha > 0.95).astype(np.float32)
    weight = cv2.GaussianBlur(opaque, (0, 0), side / 25)
    hair_color = cv2.GaussianBlur(rgb * opaque[..., None], (0, 0), side / 25) / np.maximum(weight, 1e-4)[..., None]
    contrast = np.linalg.norm(hair_color - plate, axis=2)
    usual = max(level * 1.5, float(np.percentile(thin[new], 80)))
    # Hair close to the background colour: that ratio says nothing, so compare with the hairs themselves.
    similar = float(np.clip((0.6 - np.median(contrast[new])) / 0.1, 0, 1))
    full = np.maximum(contrast, usual) * (1 - similar) + usual * similar
    grown = (cv2.dilate(lines.astype(np.uint8), np.ones((3, 3), np.uint8)) > 0) & zone
    return np.where(grown, np.clip(thin / full, 0, 1), 0).astype(np.float32), similar


def refine(image, alpha, box=None, chin=None):
    """Closed-form matting of the uncertain edge only (fine strands and the gaps between them)."""
    import cv2
    import numpy as np
    from pymatting import estimate_alpha_cf
    x0, y0, x1, y1 = box or (0, 0, image.width, image.height)
    part = alpha[y0:y1, x0:x1]
    ratio = min(1.0, 800 / max(part.shape))
    size = (max(1, round(part.shape[1] * ratio)), max(1, round(part.shape[0] * ratio)))
    rgb = cv2.resize(np.asarray(image.convert("RGB"))[y0:y1, x0:x1], size, interpolation=cv2.INTER_AREA) / 255.0
    small = cv2.resize(part, size, interpolation=cv2.INTER_AREA)
    kernel = np.ones((5, 5), np.uint8)
    fg = cv2.erode((small > 0.94).astype(np.uint8), kernel, borderValue=1) > 0
    bg = cv2.erode((small < 0.04).astype(np.uint8), kernel, borderValue=1) > 0
    if not fg.any() or not bg.any() or (fg | bg).all():
        return alpha
    trimap = np.full(small.shape, 0.5)
    trimap[fg], trimap[bg] = 1, 0
    from pymatting import ichol
    try:
        # The default reserves about 4 GB up front; a few times the matrix size is enough.
        fine = estimate_alpha_cf(rgb, trimap, preconditioner=lambda a: ichol(a, max_nnz=int(4 * a.nnz)))
    except ValueError:
        fine = estimate_alpha_cf(rgb, trimap)
    fine = np.asarray(fine, dtype=np.float32)
    if not np.isfinite(fine).all():
        return alpha
    fine = np.clip((fine - 0.08) / 0.92, 0, 1)   # drop faint haze around short hair
    strands, similar = find_strands(rgb, small, None if chin is None else (chin - y0) * ratio)
    if strands.any():
        # Only where nothing was found nearby, so edges that are already good stay as they are.
        # With similar colours the edges are not good yet: add everywhere.
        found = cv2.dilate((fine > 0.25).astype(np.uint8), np.ones((3, 3), np.uint8)) > 0
        fine = np.maximum(fine, np.where(found, strands * similar, strands))
    out = alpha.copy()
    out[y0:y1, x0:x1] = np.clip(cv2.resize(fine, (part.shape[1], part.shape[0]), interpolation=cv2.INTER_LINEAR), 0, 1)
    return out


def body_missing(alpha, face_box):
    """True if the picture continues below the neck but the cutout does not."""
    if face_box is None:
        return False
    x, y, w, h = (float(v) for v in face_box[:4])
    left, right = int(max(0, x)), int(max(0, x + w))
    # Thin rows, so that a band missing between the neck and the chest is also found.
    for step in range(12, 24):
        top, bottom = int(y + step * h / 10), int(y + (step + 1) * h / 10)
        if bottom > alpha.shape[0]:
            break
        band = alpha[max(0, top):bottom, left:right]
        if band.size and float(band.mean()) < 0.5:
            return True
    return False


def restore_body(alpha, other, face_box):
    """Take the body (below the chin only) from a second mask. The hair is left alone."""
    import numpy as np
    _, y, _, h = (float(v) for v in face_box[:4])
    rows = np.arange(alpha.shape[0], dtype=np.float32)[:, None]
    weight = np.clip((rows - (y + 1.02 * h)) / max(1.0, 0.12 * h), 0, 1)
    solid = np.clip((other - 0.2) / 0.5, 0, 1)   # no see-through shirt
    return np.maximum(alpha, solid * weight)


def compose(image, alpha):
    """Remove background colour from translucent edges; keep opaque pixels and existing transparency."""
    import numpy as np
    from PIL import Image
    from pymatting import estimate_foreground_ml
    source = np.asarray(image.convert("RGBA"))
    alpha = np.clip(alpha, 0, 1).astype(np.float32)
    alpha[alpha < 0.02] = 0
    alpha[alpha > 0.98] = 1
    rgb = source[..., :3].astype(np.float32) / 255.0
    color = np.round(np.clip(estimate_foreground_ml(rgb, alpha), 0, 1) * 255).astype(np.uint8)
    opaque = alpha >= 0.995
    color[opaque] = source[..., :3][opaque]
    a8 = np.minimum(np.round(alpha * 255).astype(np.uint8), source[..., 3])
    return Image.fromarray(np.dstack([color, a8]), "RGBA")


def cutout(image, session, face_box=None, body_mask=None, on_body=None):
    """body_mask(rgb) returns a second mask; it is called only when the body has vanished."""
    alpha = estimate_alpha(image, session, face_box)
    if body_mask is not None and body_missing(alpha, face_box):
        other = body_mask(image.convert("RGB"))
        fixed = restore_body(alpha, other, face_box)
        restored = not body_missing(fixed, face_box)
        if restored:
            alpha = fixed
        if on_body:
            on_body(restored)
    chin = face_box[1] + face_box[3] if face_box is not None else None
    return compose(image, refine(image, alpha, head_box(face_box, image.size), chin))

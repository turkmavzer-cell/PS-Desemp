#!/usr/bin/env python3
"""MeChi Studio — Sade ve Yuksek Kaliteli 2-Modlu Katman Motoru.

Modlar:
  1) zeminden_ayir : Deseni algilar, zemin rengini analiz eder ve sifir haleyle
                     (Color-to-Alpha Porter-Duff Unmixing / karmasik zeminde ISNet ONNX)
                     zeminden ayirir.
  2) renk_ayir_soft: Zemini temizler ve desendeki renkleri yumusak gecisli
                     (Soft Color Unmixing + Exact Porter-Duff Over) katmanlara ayirir.
"""
from __future__ import annotations

import os
import re
import urllib.request
from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple

import cv2
import numpy as np
from PIL import Image


@dataclass
class SadeLayerOutput:
    name: str
    rgba: np.ndarray
    kind: str = "color"
    visible: bool = True


_ISNET_URL = "https://github.com/danielgatis/rembg/releases/download/v0.0.0/isnet-general-use.onnx"


def _isnet_model_path() -> str:
    local_app = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(local_app, "MeChiStudio", "models", "bg_remove", "isnet-general-use.onnx")


def ensure_isnet_model(log_cb: Optional[Callable[[str], None]] = None) -> str:
    """Karmasik zeminler icin ISNet ONNX modelini yerel AppData'da hazirlar."""
    dst = _isnet_model_path()
    if os.path.isfile(dst) and os.path.getsize(dst) > 10_000_000:
        return dst
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    tmp = dst + ".part"
    try:
        if log_cb:
            log_cb("Karmaşık zemin için ISNet AI modeli indiriliyor (~176 MB, tek seferlik)...")
        urllib.request.urlretrieve(_ISNET_URL, tmp)
        if os.path.isfile(tmp) and os.path.getsize(tmp) > 10_000_000:
            os.replace(tmp, dst)
            return dst
    except Exception:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    return ""


def _unique_name(base: str, used: set[str]) -> str:
    clean = re.sub(r"[^A-Za-z0-9_.-]+", "_", (base or "Katman")).strip("_.") or "Katman"
    if clean not in used:
        used.add(clean)
        return clean
    idx = 2
    while f"{clean}_{idx}" in used:
        idx += 1
    out = f"{clean}_{idx}"
    used.add(out)
    return out


def _rgb_to_lab_f32(rgb_u8: np.ndarray) -> np.ndarray:
    """uint8 RGB (H,W,3) veya (N,1,3) -> OpenCV float32 CIE Lab (L:0..100, a/b:-128..127)."""
    lab_u8 = cv2.cvtColor(rgb_u8, cv2.COLOR_RGB2LAB).astype(np.float32)
    lab = np.empty_like(lab_u8)
    lab[..., 0] = lab_u8[..., 0] * (100.0 / 255.0)
    lab[..., 1] = lab_u8[..., 1] - 128.0
    lab[..., 2] = lab_u8[..., 2] - 128.0
    return lab


def _rgb_vec_to_lab(rgb_vec: np.ndarray) -> np.ndarray:
    """(N, 3) float/uint8 RGB -> (N, 3) float32 Lab."""
    arr = np.clip(np.round(rgb_vec), 0, 255).astype(np.uint8).reshape(-1, 1, 3)
    return _rgb_to_lab_f32(arr).reshape(-1, 3)


def detect_background_color_and_uniformity(im_rgba: np.ndarray) -> Tuple[np.ndarray, float, bool]:
    """Dort kenar seridinden baskin zemin rengini, homojenlik oranini ve seffaf kaynak durumunu dondurur."""
    H, W = im_rgba.shape[:2]
    rgb = im_rgba[..., :3]
    alpha = im_rgba[..., 3]

    already_transparent = float((alpha < 10).mean()) >= 0.05
    bw = max(4, min(H, W) // 40)

    border_pixels = np.concatenate(
        [
            rgb[:bw, :, :].reshape(-1, 3),
            rgb[-bw:, :, :].reshape(-1, 3),
            rgb[:, :bw, :].reshape(-1, 3),
            rgb[:, -bw:, :].reshape(-1, 3),
        ],
        axis=0,
    )
    if already_transparent:
        # Seffaf kaynakta yari saydam/opak olmayan bolgeler disinda opak kenar varsa onu yoksay
        bg_rgb = np.array([255, 255, 255], dtype=np.uint8)
        return bg_rgb, 1.0, True

    # Medyan tabanli baskin zemin rengi (kose ve kenar gurultusune dayanikli)
    bg_med = np.median(border_pixels, axis=0)
    bg_rgb = np.clip(np.round(bg_med), 0, 255).astype(np.uint8)

    # Kenar piksellerinin Lab uzayinda baskin zemin rengine yakinlik orani
    sample_step = max(1, len(border_pixels) // 8000)
    b_samp = border_pixels[::sample_step]
    b_lab = _rgb_vec_to_lab(b_samp)
    bg_lab = _rgb_vec_to_lab(bg_rgb.reshape(1, 3))[0]
    de = np.linalg.norm(b_lab - bg_lab[None, :], axis=1)
    uniform_ratio = float((de < 10.0).mean())

    # Eger kenarların büyük kısmı uniform ise, tam zemin piksellerinin medyanını rafine et
    if uniform_ratio >= 0.50:
        inliers = b_samp[de < 10.0]
        if len(inliers) > 0:
            bg_rgb = np.clip(np.round(np.median(inliers, axis=0)), 0, 255).astype(np.uint8)

    return bg_rgb, uniform_ratio, False


def _run_isnet_alpha(rgb_u8: np.ndarray, log_cb: Optional[Callable[[str], None]] = None) -> Optional[np.ndarray]:
    """Karmasik zeminler icin ISNet ONNX modeli ile yumusak on plan alfasi [0..1] uretir."""
    model_path = ensure_isnet_model(log_cb=log_cb)
    if not model_path:
        return None
    try:
        import onnxruntime as ort
    except Exception:
        return None

    H, W = rgb_u8.shape[:2]
    inp_size = 1024
    resized = cv2.resize(rgb_u8, (inp_size, inp_size), interpolation=cv2.INTER_LINEAR).astype(np.float32) / 255.0
    # ISNet standard normalization: (x - 0.5) / 1.0
    normed = (resized - 0.5)
    chw = np.transpose(normed, (2, 0, 1))[None, ...].astype(np.float32)

    providers = ["CPUExecutionProvider"]
    try:
        avail = ort.get_available_providers()
        if "CUDAExecutionProvider" in avail:
            providers = ["CUDAExecutionProvider", "CPUExecutionProvider"]
    except Exception:
        pass

    sess = ort.InferenceSession(model_path, providers=providers)
    in_name = sess.get_inputs()[0].name
    out = sess.run(None, {in_name: chw})[0]
    pred = np.squeeze(out).astype(np.float32)
    pmin, pmax = float(pred.min()), float(pred.max())
    if pmax > pmin + 1e-6:
        pred = (pred - pmin) / (pmax - pmin)
    else:
        pred = np.zeros_like(pred)
    alpha = cv2.resize(pred, (W, H), interpolation=cv2.INTER_LINEAR)
    alpha = np.where(alpha < 0.03, 0.0, alpha)
    return np.clip(alpha, 0.0, 1.0)


def _grabcut_alpha_fallback(rgb_u8: np.ndarray) -> np.ndarray:
    """ONNX model yoksa GrabCut + yumusak kenar ile on plan maskesi uretir."""
    H, W = rgb_u8.shape[:2]
    mask = np.zeros((H, W), np.uint8)
    pad_x = max(4, int(W * 0.05))
    pad_y = max(4, int(H * 0.05))
    rect = (pad_x, pad_y, max(4, W - 2 * pad_x), max(4, H - 2 * pad_y))
    bgd = np.zeros((1, 65), np.float64)
    fgd = np.zeros((1, 65), np.float64)
    try:
        cv2.grabCut(cv2.cvtColor(rgb_u8, cv2.COLOR_RGB2BGR), mask, rect, bgd, fgd, 4, cv2.GC_INIT_WITH_RECT)
        fg = np.where((mask == cv2.GC_FGD) | (mask == cv2.GC_PR_FGD), 1.0, 0.0).astype(np.float32)
    except Exception:
        fg = np.ones((H, W), dtype=np.float32)
    alpha = cv2.GaussianBlur(fg, (0, 0), 1.2)
    return np.clip(np.where(alpha < 0.03, 0.0, alpha), 0.0, 1.0)


def extract_foreground_unmixed(
    im_rgba: np.ndarray,
    log_cb: Optional[Callable[[str], None]] = None,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, float]:
    """Girdiden zemin rengini analiz edip arindirilmis on plan (fg_rgb_u8, fg_alpha_f32, bg_rgb_u8, uniform_ratio) dondurur."""
    rgb_u8 = im_rgba[..., :3]
    bg_rgb, uniform_ratio, already_transparent = detect_background_color_and_uniformity(im_rgba)

    if already_transparent:
        fg_alpha = im_rgba[..., 3].astype(np.float32) / 255.0
        fg_rgb = rgb_u8.copy()
        return fg_rgb, fg_alpha, bg_rgb, 1.0

    if uniform_ratio >= 0.68:
        # Duz / tek-ton zemin: Genel Color-to-Alpha (Porter-Duff Unmixing)
        c = rgb_u8.astype(np.float32) / 255.0
        b = bg_rgb.astype(np.float32) / 255.0

        a_ch = np.zeros_like(c)
        for ch in range(3):
            bc = float(b[ch])
            cc = c[..., ch]
            pos = cc > bc
            neg = cc < bc
            a_pos = (cc - bc) / max(1.0 - bc, 1e-4)
            a_neg = (bc - cc) / max(bc, 1e-4)
            a_ch[..., ch] = np.where(pos, a_pos, np.where(neg, a_neg, 0.0))

        a_min = np.max(a_ch, axis=2)

        # Referans PSD ile dogrulanan yumusak gecis egrisi
        eps = 0.016
        solid_thr = 0.65
        alpha = np.where(
            a_min > eps,
            np.clip((a_min - eps) / (solid_thr - eps), 0.0, 1.0),
            0.0,
        )
        alpha = np.where(a_min > eps, np.maximum(alpha, a_min), 0.0).astype(np.float32)

        # Izole tekil JPEG sıkıştırma tozlarını temizle
        mean3 = cv2.boxFilter(alpha, -1, (3, 3), normalize=True)
        alpha = np.where((alpha < 0.035) & (mean3 < 0.012), 0.0, alpha)
        alpha = np.clip(alpha, 0.0, 1.0)

        # Zero-halo renk arindirma: F = B + (C - B) / alpha
        a_safe = np.maximum(alpha[..., None], 1e-4)
        f = b[None, None, :] + (c - b[None, None, :]) / a_safe
        f = np.clip(f, 0.0, 1.0)
        # Tam seffaf piksellerde renk tasimayi sifirla (temiz dosya boyutu ve kenar)
        f[alpha <= 0.0] = 0.0
        fg_rgb = np.clip(np.round(f * 255.0), 0, 255).astype(np.uint8)
        return fg_rgb, alpha, bg_rgb, uniform_ratio

    # Karmasik / fotografik zemin: ISNet ONNX -> GrabCut fallback
    if log_cb:
        log_cb(f"Karmaşık zemin algılandı (homojenlik=%{uniform_ratio * 100:.0f}); AI zemin ayrımı çalışıyor...")
    alpha = _run_isnet_alpha(rgb_u8, log_cb=log_cb)
    if alpha is None:
        if log_cb:
            log_cb("ONNX model kullanılamadı; GrabCut yedek motoruna geçildi.")
        alpha = _grabcut_alpha_fallback(rgb_u8)

    # Kenarlarda yerel zemin renginden renk arindirma
    bg_blur = cv2.GaussianBlur(rgb_u8.astype(np.float32), (0, 0), 8.0) / 255.0
    c = rgb_u8.astype(np.float32) / 255.0
    semi = (alpha > 0.02) & (alpha < 0.90)
    f = c.copy()
    a_safe = np.maximum(alpha[..., None], 0.12)
    f_unmix = np.clip(bg_blur + (c - bg_blur) / a_safe, 0.0, 1.0)
    f[semi] = f_unmix[semi]
    f[alpha <= 0.0] = 0.0
    fg_rgb = np.clip(np.round(f * 255.0), 0, 255).astype(np.uint8)
    return fg_rgb, alpha.astype(np.float32), bg_rgb, uniform_ratio


def separate_background_clean(
    im_rgba: np.ndarray,
    log_cb: Optional[Callable[[str], None]] = None,
) -> Tuple[List[SadeLayerOutput], float]:
    """Deseni zemin renginden sıfır haleyle ayirir: Arka_Plan + Desen."""
    H, W = im_rgba.shape[:2]
    fg_rgb, fg_alpha, bg_rgb, uniform_ratio = extract_foreground_unmixed(im_rgba, log_cb=log_cb)

    if log_cb:
        log_cb(
            f"Zemin rengi: RGB({int(bg_rgb[0])}, {int(bg_rgb[1])}, {int(bg_rgb[2])}) "
            f"(homojenlik=%{uniform_ratio * 100:.0f})"
        )

    bg_rgba = np.empty((H, W, 4), dtype=np.uint8)
    bg_rgba[..., :3] = bg_rgb[None, None, :]
    bg_rgba[..., 3] = 255

    fg_rgba = np.empty((H, W, 4), dtype=np.uint8)
    fg_rgba[..., :3] = fg_rgb
    fg_rgba[..., 3] = np.clip(np.round(fg_alpha * 255.0), 0, 255).astype(np.uint8)

    # Birlesim dogrulamasi (Arka_Plan uzerine Desen)
    a3 = fg_alpha[..., None]
    comp = bg_rgb.astype(np.float32)[None, None, :] * (1.0 - a3) + fg_rgb.astype(np.float32) * a3
    err = float(np.abs(comp - im_rgba[..., :3].astype(np.float32)).mean())

    layers = [
        SadeLayerOutput(name="Arka_Plan", rgba=bg_rgba, kind="background", visible=True),
        SadeLayerOutput(name="Desen", rgba=fg_rgba, kind="subject", visible=True),
    ]
    return layers, err


# ---------------------------------------------------------------------------
# 2. Yumusak Gecisli Renk Ayirma (Soft Color Unmixing)
# ---------------------------------------------------------------------------

def _name_lab_color(lab_vec: np.ndarray) -> str:
    L, a, b = float(lab_vec[0]), float(lab_vec[1]), float(lab_vec[2])
    C = float(np.hypot(a, b))
    if L < 23.0 and C < 24.0:
        return "Siyah"
    if L > 85.0 and C < 16.0:
        return "Beyaz"
    if C < 14.0:
        return "Gri"
    hue = float(np.degrees(np.arctan2(b, a))) % 360.0
    if hue < 44.0 or hue >= 330.0:
        if C < 42.0 and L < 50.0 and b > 5.0:
            return "Kahverengi"
        if L > 64.0 and a < 42.0 and hue < 44.0:
            return "Pembe" if b < 18.0 else "Turuncu"
        return "Kirmizi"
    if 44.0 <= hue < 64.0:
        return "Kahverengi" if L < 50.0 else "Turuncu"
    if 64.0 <= hue < 112.0:
        return "Sari"
    if 112.0 <= hue < 168.0:
        return "Yesil"
    if 168.0 <= hue < 208.0:
        return "Turkuaz"
    if 208.0 <= hue < 292.0:
        return "Mavi"
    if 292.0 <= hue < 330.0:
        return "Mor" if L < 60.0 else "Pembe"
    return "Kirmizi"


def _kmeans_weighted_lab(pts_lab: np.ndarray, weights: np.ndarray, k: int, iters: int = 18) -> np.ndarray:
    """Agirlikli deterministik K-Means++ (OpenCV/NumPy)."""
    n = len(pts_lab)
    if n == 0 or k <= 0:
        return np.zeros((0, 3), dtype=np.float32)
    k = min(k, n)
    rng = np.random.default_rng(42)

    # K-Means++ baslangici (en yuksek agirlikli noktadan basla)
    centers = np.empty((k, 3), dtype=np.float32)
    first = int(np.argmax(weights))
    centers[0] = pts_lab[first]
    min_d2 = np.sum((pts_lab - centers[0]) ** 2, axis=1)
    for c_idx in range(1, k):
        prob = min_d2 * weights
        s = float(prob.sum())
        if s <= 1e-8:
            centers[c_idx] = pts_lab[rng.integers(0, n)]
        else:
            nxt = int(np.argmax(prob))
            centers[c_idx] = pts_lab[nxt]
        d2 = np.sum((pts_lab - centers[c_idx]) ** 2, axis=1)
        min_d2 = np.minimum(min_d2, d2)

    for _ in range(iters):
        dists = np.sum((pts_lab[:, None, :] - centers[None, :, :]) ** 2, axis=2)
        labels = np.argmin(dists, axis=1)
        new_centers = centers.copy()
        for ci in range(k):
            m = labels == ci
            if np.any(m):
                w_m = weights[m, None]
                new_centers[ci] = (pts_lab[m] * w_m).sum(axis=0) / max(float(w_m.sum()), 1e-6)
        if np.max(np.linalg.norm(new_centers - centers, axis=1)) < 0.25:
            centers = new_centers
            break
        centers = new_centers
    return centers


def discover_soft_palette(
    fg_rgb: np.ndarray,
    fg_alpha: np.ndarray,
    bg_rgb: np.ndarray,
    max_colors: int = 0,
) -> List[Tuple[str, np.ndarray]]:
    """On plandaki ana pigment renklerini (Siyah, Beyaz ve kromatik kumeler) otomatik kesfeder."""
    fg_mask = fg_alpha >= 0.30
    total_fg = int(fg_mask.sum())
    if total_fg < 16:
        return [("Desen", np.array([60.0, 0.0, 0.0], dtype=np.float32))]

    ys, xs = np.where(fg_mask)
    step = max(1, len(ys) // 60000)
    samp_rgb = fg_rgb[ys[::step], xs[::step]]
    samp_alpha = fg_alpha[ys[::step], xs[::step]]
    samp_lab = _rgb_vec_to_lab(samp_rgb)
    n_samp = len(samp_lab)

    L = samp_lab[:, 0]
    C = np.hypot(samp_lab[:, 1], samp_lab[:, 2])
    bg_lab = _rgb_vec_to_lab(bg_rgb.reshape(1, 3))[0]
    bg_is_white = float(bg_lab[0]) > 82.0 and float(np.hypot(bg_lab[1], bg_lab[2])) < 18.0

    candidates: List[Tuple[np.ndarray, float, bool]] = []  # (lab, share, is_black)

    # 1) Siyah / koyu notr tespiti
    black_m = (L < 22.0) & (C < 22.0)
    black_share = float(black_m.mean())
    if black_share >= 0.0025:
        b_center = np.median(samp_lab[black_m], axis=0).astype(np.float32)
        candidates.append((b_center, black_share, True))

    # 2) Zemin beyaz degilse beyaz pigment tespiti
    white_m = (L > 86.0) & (C < 14.0) if not bg_is_white else np.zeros(n_samp, dtype=bool)
    white_share = float(white_m.mean())
    if white_share >= 0.005:
        w_center = np.median(samp_lab[white_m], axis=0).astype(np.float32)
        candidates.append((w_center, white_share, False))

    # 3) Kromatik renkler (doygunluk + opaklik agirlikli K-Means)
    chroma_m = (~black_m) & (~white_m) & (C >= 16.0) & (L >= 18.0)
    if not np.any(chroma_m):
        chroma_m = (~black_m) & (~white_m)

    if np.any(chroma_m):
        c_pts = samp_lab[chroma_m]
        c_w = (np.clip(C[chroma_m], 8.0, 95.0) / 50.0) * samp_alpha[chroma_m]
        target_k = 8 if max_colors <= 0 else max(1, max_colors - len(candidates))
        centers = _kmeans_weighted_lab(c_pts, c_w, k=min(target_k, 10))

        # Atama ve kume paylarini olc
        dists = np.linalg.norm(c_pts[:, None, :] - centers[None, :, :], axis=2)
        lbls = np.argmin(dists, axis=1)

        raw_chroma: List[Tuple[np.ndarray, float]] = []
        for ci in range(len(centers)):
            m = lbls == ci
            share = float(m.sum()) / float(n_samp)
            if share >= 0.006:
                # Kume merkezini piksel yogunluguna gore biraz daha doygun/temsilci tut
                raw_chroma.append((centers[ci], share))

        # Yakin renk kumelerini birlestir (otomatikte ayni renk ailesi de <54 dE'de birlesir)
        same_family_de = 54.0 if max_colors <= 0 else 28.0
        raw_chroma.sort(key=lambda x: x[1], reverse=True)
        merged: List[Tuple[np.ndarray, float]] = []
        for lab_c, sh in raw_chroma:
            placed = False
            cname = _name_lab_color(lab_c)
            for idx, (m_lab, m_sh) in enumerate(merged):
                de = float(np.linalg.norm(lab_c - m_lab))
                if de < 24.0 or (_name_lab_color(m_lab) == cname and de < same_family_de):
                    tot = m_sh + sh
                    merged[idx] = ((m_lab * m_sh + lab_c * sh) / tot, tot)
                    placed = True
                    break
            if not placed:
                merged.append((lab_c, sh))

        for m_lab, m_sh in merged:
            if m_sh >= 0.008 or len(merged) <= 2:
                candidates.append((m_lab.astype(np.float32), m_sh, False))

    # Kullanici maks renk siniri verdiyse en buyuk payli renkleri tut
    if max_colors > 0 and len(candidates) > max_colors:
        candidates.sort(key=lambda x: x[1], reverse=True)
        candidates = candidates[:max_colors]

    if not candidates:
        med_lab = np.median(samp_lab, axis=0).astype(np.float32)
        candidates = [(med_lab, 1.0, False)]

    # Alttan uste sirala: acik/parlak renkler altta, koyu/Siyah en ustte
    candidates.sort(key=lambda x: (1 if x[2] else 0, -float(x[0][0])))

    used_names: set[str] = {"Arka_Plan"}
    palette: List[Tuple[str, np.ndarray]] = []
    for lab_c, _, _ in candidates:
        nm = _unique_name(_name_lab_color(lab_c), used_names)
        palette.append((nm, lab_c.astype(np.float32)))
    return palette


def separate_colors_soft(
    im_rgba: np.ndarray,
    max_colors: int = 0,
    log_cb: Optional[Callable[[str], None]] = None,
) -> Tuple[List[SadeLayerOutput], float]:
    """Zemini temizler ve her rengi yumusak gecisli (Exact Porter-Duff Over) ayri katmana ayirir."""
    H, W = im_rgba.shape[:2]
    fg_rgb, fg_alpha, bg_rgb, _ = extract_foreground_unmixed(im_rgba, log_cb=log_cb)
    palette = discover_soft_palette(fg_rgb, fg_alpha, bg_rgb, max_colors=max_colors)
    K = len(palette)

    if log_cb:
        names = ", ".join(nm for nm, _ in palette)
        log_cb(f"Algılanan {K} renk katmanı: {names}")

    fg_lab = _rgb_to_lab_f32(fg_rgb)
    fg_C = np.hypot(fg_lab[..., 1], fg_lab[..., 2])
    pal_labs = np.stack([p[1] for p in palette], axis=0)  # (K, 3)

    # Her pikselin her palet rengine olan Lab uzakligi: (H, W, K)
    diff = fg_lab[..., None, :] - pal_labs[None, None, :, :]
    dist2 = np.sum(diff ** 2, axis=3)

    # Kromatik piksellerde Siyah merkezine karsi koruma cezasi
    for k_idx, (nm, _) in enumerate(palette):
        if nm.startswith("Siyah"):
            chroma_pen = np.where((fg_C > 18.0) & (fg_lab[..., 0] > 18.0), 1400.0, 0.0)
            dist2[..., k_idx] += chroma_pen

    sigma = 16.0
    inv_2s2 = 1.0 / (2.0 * sigma * sigma)
    min_d2 = np.min(dist2, axis=2, keepdims=True)
    raw_w = np.exp(-(dist2 - min_d2) * inv_2s2)

    # En guclu 3 rengi tut, zayif (<0.04) sizintilari kes ve normalize et
    if K > 3:
        top3_idx = np.argpartition(raw_w, -3, axis=2)[..., -3:]
        mask_top3 = np.zeros_like(raw_w, dtype=bool)
        np.put_along_axis(mask_top3, top3_idx, True, axis=2)
        raw_w = np.where(mask_top3, raw_w, 0.0)

    w_sum = np.maximum(raw_w.sum(axis=2, keepdims=True), 1e-6)
    w = raw_w / w_sum
    w = np.where(w < 0.04, 0.0, w)
    w_sum2 = np.maximum(w.sum(axis=2, keepdims=True), 1e-6)
    w = w / w_sum2  # (H, W, K), sum=1

    # Katman parlakliktan koyuluga sirali; ustten alta Exact Porter-Duff Over alfasi hesapla
    # p_k = w_k * fg_alpha; alpha_k = p_k / (1 - sum_{j > k} p_j)
    p = w * fg_alpha[..., None]
    alphas = np.zeros_like(p)
    upper_sum = np.zeros((H, W), dtype=np.float32)
    for k_idx in range(K - 1, -1, -1):
        pk = p[..., k_idx]
        denom = np.maximum(1.0 - upper_sum, 1e-4)
        ak = np.clip(pk / denom, 0.0, 1.0)
        ak = np.where(fg_alpha <= 0.0, 0.0, ak)
        alphas[..., k_idx] = ak
        upper_sum += pk

    # Palet Lab -> sRGB (zayif kenarlarda renk kirlenmesini onlemek icin)
    pal_u8_lab = np.empty((1, K, 3), dtype=np.uint8)
    pal_u8_lab[0, :, 0] = np.clip(np.round(pal_labs[:, 0] * (255.0 / 100.0)), 0, 255)
    pal_u8_lab[0, :, 1] = np.clip(np.round(pal_labs[:, 1] + 128.0), 0, 255)
    pal_u8_lab[0, :, 2] = np.clip(np.round(pal_labs[:, 2] + 128.0), 0, 255)
    pal_rgb = cv2.cvtColor(pal_u8_lab, cv2.COLOR_LAB2RGB)[0].astype(np.float32)  # (K, 3)

    bg_rgba = np.empty((H, W, 4), dtype=np.uint8)
    bg_rgba[..., :3] = bg_rgb[None, None, :]
    bg_rgba[..., 3] = 255

    outputs: List[SadeLayerOutput] = [
        SadeLayerOutput(name="Arka_Plan", rgba=bg_rgba, kind="background", visible=True)
    ]

    comp = bg_rgb.astype(np.float32)[None, None, :].repeat(H, axis=0).repeat(W, axis=1)
    fg_f = fg_rgb.astype(np.float32)

    for k_idx, (nm, _) in enumerate(palette):
        ak = alphas[..., k_idx]
        if not np.any(ak > 0.01):
            continue
        # Zayif kenar piksellerini pigment rengine cek, guclu piksellerde orijinal fg_rgb'yi koru
        blend_t = np.clip(ak / 0.35, 0.0, 1.0)[..., None]
        layer_rgb_f = pal_rgb[k_idx][None, None, :] * (1.0 - blend_t) + fg_f * blend_t
        layer_rgb_f[ak <= 0.005] = 0.0
        layer_rgba = np.empty((H, W, 4), dtype=np.uint8)
        layer_rgba[..., :3] = np.clip(np.round(layer_rgb_f), 0, 255).astype(np.uint8)
        layer_rgba[..., 3] = np.clip(np.round(ak * 255.0), 0, 255).astype(np.uint8)
        outputs.append(SadeLayerOutput(name=nm, rgba=layer_rgba, kind="color", visible=True))

        a3 = (layer_rgba[..., 3:4].astype(np.float32) / 255.0)
        comp = comp * (1.0 - a3) + layer_rgba[..., :3].astype(np.float32) * a3

    err = float(np.abs(comp - im_rgba[..., :3].astype(np.float32)).mean())
    return outputs, err

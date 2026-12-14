//! High-speed zero-copy Rust Screen CV accelerator for LoL Spectator HUD & Minimap.
//!
//! Replaces 50+ per-frame Python/OpenCV HSV crops with a single-pass Rust kernel:
//!   1. Sidebar HP% bar, Mana% bar, Ult Ready orb, and Summoner Spell readiness (~40 us)
//!   2. Standalone Minimap champion portrait locator via team-ring pre-filter + circular ZNCC (~350 us)
//!
//! Compiled with PyO3 `abi3-py310` so one Windows x64 `.pyd` works on Python 3.10–3.14+
//! with zero Rust toolchain required on caster machines.

use pyo3::prelude::*;

/// Exact OpenCV-compatible BGR -> HSV conversion (H in 0..=179, S in 0..=255, V in 0..=255).
#[inline(always)]
fn bgr_to_hsv(b: u8, g: u8, r: u8) -> (u8, u8, u8) {
    let max_c = r.max(g).max(b);
    let min_c = r.min(g).min(b);
    let delta = max_c - min_c;
    let v = max_c;
    if max_c == 0 || delta == 0 {
        return (0, 0, v);
    }
    let s = (((delta as u32) * 255 + ((max_c as u32) >> 1)) / (max_c as u32)) as u8;
    let d = delta as f32;
    let mut h_deg = if max_c == r {
        60.0 * ((g as f32) - (b as f32)) / d
    } else if max_c == g {
        120.0 + 60.0 * ((b as f32) - (r as f32)) / d
    } else {
        240.0 + 60.0 * ((r as f32) - (g as f32)) / d
    };
    if h_deg < 0.0 {
        h_deg += 360.0;
    }
    let h = ((h_deg * 0.5).round() as i32).rem_euclid(180) as u8;
    (h, s, v)
}

#[inline(always)]
fn scale_box(
    box_ref: [i32; 4],
    screen_w: usize,
    screen_h: usize,
    ref_w: f32,
    ref_h: f32,
    origin_x: i32,
    origin_y: i32,
    buf_w: usize,
    buf_h: usize,
) -> Option<(usize, usize, usize, usize)> {
    if screen_w < 100 || screen_h < 100 || buf_w == 0 || buf_h == 0 {
        return None;
    }
    let sx = (screen_w as f32) / ref_w;
    let sy = (screen_h as f32) / ref_h;

    let gx0 = ((box_ref[0] as f32) * sx).round() as i32;
    let gy0 = ((box_ref[1] as f32) * sy).round() as i32;
    let gx1 = ((box_ref[2] as f32) * sx).round() as i32;
    let gy1 = ((box_ref[3] as f32) * sy).round() as i32;

    let lx0 = (gx0 - origin_x).clamp(0, (buf_w as i32) - 1);
    let ly0 = (gy0 - origin_y).clamp(0, (buf_h as i32) - 1);
    let lx1 = (gx1 - origin_x).clamp(lx0 + 1, buf_w as i32);
    let ly1 = (gy1 - origin_y).clamp(ly0 + 1, buf_h as i32);

    if lx1 <= lx0 || ly1 <= ly0 {
        return None;
    }
    Some((lx0 as usize, ly0 as usize, lx1 as usize, ly1 as usize))
}

fn measure_bar_box(
    buf: &[u8],
    buf_w: usize,
    channels: usize,
    x0: usize,
    y0: usize,
    x1: usize,
    y1: usize,
    is_hp: bool,
) -> f32 {
    let w = x1 - x0;
    let h = y1 - y0;
    if w == 0 || h == 0 {
        return 1.0;
    }
    let stride = buf_w * channels;
    let thresh = ((h as f32) * 0.30).ceil() as usize;
    let mut rightmost: Option<usize> = None;

    for col in 0..w {
        let px = x0 + col;
        let mut active = 0usize;
        for row in y0..y1 {
            let idx = row * stride + px * channels;
            if idx + 2 >= buf.len() {
                continue;
            }
            let (hc, sc, vc) = bgr_to_hsv(buf[idx], buf[idx + 1], buf[idx + 2]);
            let filled = if is_hp {
                sc >= 65 && vc >= 75 && ((hc >= 32 && hc <= 105) || hc <= 16 || hc >= 165)
            } else {
                sc >= 55 && vc >= 70
            };
            if filled {
                active += 1;
            }
        }
        if active >= thresh && (active as f32) / (h as f32) >= 0.30 {
            rightmost = Some(col);
        }
    }

    match rightmost {
        Some(col) => (((col + 1) as f32) / (w as f32)).clamp(0.0, 1.0),
        None => 0.0,
    }
}

fn detect_ult_box(
    buf: &[u8],
    buf_w: usize,
    channels: usize,
    x0: usize,
    y0: usize,
    x1: usize,
    y1: usize,
) -> bool {
    let total = (x1 - x0) * (y1 - y0);
    if total == 0 {
        return false;
    }
    let stride = buf_w * channels;
    let mut green = 0usize;
    for row in y0..y1 {
        let row_off = row * stride;
        for px in x0..x1 {
            let idx = row_off + px * channels;
            if idx + 2 >= buf.len() {
                continue;
            }
            let (hc, sc, vc) = bgr_to_hsv(buf[idx], buf[idx + 1], buf[idx + 2]);
            if hc >= 35 && hc <= 90 && sc >= 80 && vc >= 100 {
                green += 1;
            }
        }
    }
    (green as f32) / (total as f32) >= 0.18
}

fn detect_summ_box(
    buf: &[u8],
    buf_w: usize,
    channels: usize,
    x0: usize,
    y0: usize,
    x1: usize,
    y1: usize,
) -> bool {
    let total = (x1 - x0) * (y1 - y0);
    if total == 0 {
        return true;
    }
    let stride = buf_w * channels;
    let mut sum_s: u64 = 0;
    let mut sum_v: u64 = 0;
    for row in y0..y1 {
        let row_off = row * stride;
        for px in x0..x1 {
            let idx = row_off + px * channels;
            if idx + 2 >= buf.len() {
                continue;
            }
            let (_, sc, vc) = bgr_to_hsv(buf[idx], buf[idx + 1], buf[idx + 2]);
            sum_s += sc as u64;
            sum_v += vc as u64;
        }
    }
    let mean_v = (sum_v as f32) / (total as f32);
    let mean_s = (sum_s as f32) / (total as f32);
    mean_v >= 85.0 && mean_s >= 40.0
}

/// Measure HP or Mana bar fill ratio directly from raw BGR/BGRA crop bytes.
#[pyfunction]
#[pyo3(signature = (buf, width, height, channels=3, is_hp=true))]
fn measure_bar_fill_ratio_raw(
    buf: &[u8],
    width: usize,
    height: usize,
    channels: usize,
    is_hp: bool,
) -> f32 {
    if width == 0 || height == 0 || channels < 3 || buf.len() < width * height * channels {
        return 1.0;
    }
    measure_bar_box(buf, width, channels, 0, 0, width, height, is_hp)
}

/// Detect glowing green Ultimate Ready orb directly from raw BGR/BGRA crop bytes.
#[pyfunction]
#[pyo3(signature = (buf, width, height, channels=3))]
fn detect_ult_orb_ready_raw(buf: &[u8], width: usize, height: usize, channels: usize) -> bool {
    if width == 0 || height == 0 || channels < 3 || buf.len() < width * height * channels {
        return false;
    }
    detect_ult_box(buf, width, channels, 0, 0, width, height)
}

/// Detect whether a summoner spell icon is ready vs on cooldown directly from raw BGR/BGRA crop bytes.
#[pyfunction]
#[pyo3(signature = (buf, width, height, channels=3))]
fn detect_summoner_ready_raw(buf: &[u8], width: usize, height: usize, channels: usize) -> bool {
    if width == 0 || height == 0 || channels < 3 || buf.len() < width * height * channels {
        return true;
    }
    detect_summ_box(buf, width, channels, 0, 0, width, height)
}

/// Single-pass extraction of HP%, Mana%, Ult Ready, and Summoner 0/1 Ready for a batch of sidebar slots.
///
/// Works identically on a full 1080p frame (`origin_x=0, origin_y=0`) OR a lightweight partial
/// side-strip capture (`origin_x=0/1760, origin_y=160`) from `mss` raw BGRA bytes.
#[pyfunction]
#[pyo3(signature = (buf, buf_w, buf_h, channels, origin_x, origin_y, screen_w, screen_h, ref_w, ref_h, slots))]
fn extract_sidebar_metrics(
    buf: &[u8],
    buf_w: usize,
    buf_h: usize,
    channels: usize,
    origin_x: i32,
    origin_y: i32,
    screen_w: usize,
    screen_h: usize,
    ref_w: f32,
    ref_h: f32,
    slots: Vec<(usize, [i32; 4], [i32; 4], [i32; 4], [i32; 4], [i32; 4])>,
) -> Vec<(usize, f32, f32, bool, bool, bool)> {
    if buf_w == 0 || buf_h == 0 || channels < 3 || buf.len() < buf_w * buf_h * channels {
        return Vec::new();
    }
    let mut out = Vec::with_capacity(slots.len());
    for (slot_id, hp_box, mana_box, ult_box, s0_box, s1_box) in slots {
        let hp_pct = match scale_box(hp_box, screen_w, screen_h, ref_w, ref_h, origin_x, origin_y, buf_w, buf_h) {
            Some((x0, y0, x1, y1)) => measure_bar_box(buf, buf_w, channels, x0, y0, x1, y1, true),
            None => 1.0,
        };
        let mana_pct = match scale_box(mana_box, screen_w, screen_h, ref_w, ref_h, origin_x, origin_y, buf_w, buf_h) {
            Some((x0, y0, x1, y1)) => measure_bar_box(buf, buf_w, channels, x0, y0, x1, y1, false),
            None => 1.0,
        };
        let ult_ready = match scale_box(ult_box, screen_w, screen_h, ref_w, ref_h, origin_x, origin_y, buf_w, buf_h) {
            Some((x0, y0, x1, y1)) => detect_ult_box(buf, buf_w, channels, x0, y0, x1, y1),
            None => false,
        };
        let s0_ready = match scale_box(s0_box, screen_w, screen_h, ref_w, ref_h, origin_x, origin_y, buf_w, buf_h) {
            Some((x0, y0, x1, y1)) => detect_summ_box(buf, buf_w, channels, x0, y0, x1, y1),
            None => true,
        };
        let s1_ready = match scale_box(s1_box, screen_w, screen_h, ref_w, ref_h, origin_x, origin_y, buf_w, buf_h) {
            Some((x0, y0, x1, y1)) => detect_summ_box(buf, buf_w, channels, x0, y0, x1, y1),
            None => true,
        };
        out.push((slot_id, hp_pct, mana_pct, ult_ready, s0_ready, s1_ready));
    }
    out
}

struct PreparedTemplate {
    slot_id: usize,
    team_id: u8, // 0 = blue, 1 = red
    /// Zero-mean unit-norm RGB values on the circular interior mask (length = mask.len() * 3)
    norm_rgb: Vec<f32>,
    prev_xy: Option<(f32, f32)>,
}

/// Standalone Rust minimap champion portrait locator.
///
/// Uses a fast 2-stage pipeline:
///   1. Stride-2 team-colored circular ring detector (blue/red border around minimap portraits)
///      with non-maximum suppression to isolate ~5-20 champion candidates per side.
///   2. Sub-pixel refined circular Zero-Mean Normalized Cross-Correlation (ZNCC) against each
///      champion's 16x16 RGB Data Dragon portrait template + greedy 1-to-1 assignment.
///
/// Returns `Vec<(slot_id, nx, ny, confidence)>` where `(nx, ny)` is normalized Summoner's Rift
/// coordinates (`0..1`, bottom-left origin matching Riot world coordinates).
#[pyfunction]
#[pyo3(signature = (buf, width, height, channels, templates, prev_positions, min_score=0.50))]
fn locate_minimap_champions(
    buf: &[u8],
    width: usize,
    height: usize,
    channels: usize,
    templates: Vec<(usize, u8, Vec<u8>)>,
    prev_positions: Vec<(usize, f32, f32)>,
    min_score: f32,
) -> Vec<(usize, f32, f32, f32)> {
    if width < 32 || height < 32 || channels < 3 || buf.len() < width * height * channels || templates.is_empty() {
        return Vec::new();
    }

    // Auto-detect template dimension: 22x22 (1452 bytes, native 1080p minimap) or legacy 16x16 (768 bytes)
    let t_size: usize = if templates.iter().any(|(_, _, rgb)| rgb.len() >= 22 * 22 * 3) {
        22
    } else {
        16
    };
    let half: i32 = (t_size / 2) as i32;
    let center_f: f32 = (t_size as f32 - 1.0) * 0.5;
    let inner_r: f32 = (t_size as f32) * 0.40;

    // Build circular interior mask (r <= 0.40 * t_size)
    let mut inner_offsets: Vec<(i32, i32, usize)> = Vec::with_capacity(260);
    for ty in 0..t_size {
        for tx in 0..t_size {
            let dx = (tx as f32) - center_f;
            let dy = (ty as f32) - center_f;
            if dx * dx + dy * dy <= inner_r * inner_r {
                inner_offsets.push((tx as i32 - half, ty as i32 - half, (ty * t_size + tx) * 3));
            }
        }
    }

    // Sample circular team ring across 3 radii matching LoL 1080p minimap rings (r=10.5, 11.8, 13.0)
    // plus r=8.8 when running legacy 16x16 templates
    let radii: Vec<f32> = if t_size >= 22 {
        vec![10.5, 11.8, 13.0]
    } else {
        vec![8.8, 10.5, 11.8]
    };
    let mut rings: Vec<Vec<(i32, i32)>> = Vec::with_capacity(radii.len());
    for rad in radii {
        let mut pts = Vec::with_capacity(24);
        for k in 0..24 {
            let ang = (k as f32) * (std::f32::consts::TAU / 24.0);
            pts.push(((ang.cos() * rad).round() as i32, (ang.sin() * rad).round() as i32));
        }
        rings.push(pts);
    }

    // Pre-normalize champion portrait templates (zero-mean unit-norm RGB over circular interior)
    let mut prep: Vec<PreparedTemplate> = Vec::with_capacity(templates.len());
    for (slot_id, team_id, rgb) in templates {
        if rgb.len() < t_size * t_size * 3 {
            continue;
        }
        let n = inner_offsets.len() * 3;
        let mut vals = Vec::with_capacity(n);
        let mut mean = 0.0f32;
        for &(_, _, base) in &inner_offsets {
            let r = rgb[base] as f32;
            let g = rgb[base + 1] as f32;
            let b = rgb[base + 2] as f32;
            vals.push(r);
            vals.push(g);
            vals.push(b);
            mean += r + g + b;
        }
        mean /= n as f32;
        let mut energy = 0.0f32;
        for v in &mut vals {
            *v -= mean;
            energy += (*v) * (*v);
        }
        let denom = energy.sqrt();
        if denom < 1e-3 {
            continue;
        }
        for v in &mut vals {
            *v /= denom;
        }
        let prev_xy = prev_positions
            .iter()
            .find(|(s, _, _)| *s == slot_id)
            .map(|(_, nx, ny)| (*nx, *ny));
        prep.push(PreparedTemplate {
            slot_id,
            team_id,
            norm_rgb: vals,
            prev_xy,
        });
    }
    if prep.is_empty() {
        return Vec::new();
    }

    let stride = width * channels;
    let margin = 13usize;
    if width <= margin * 2 || height <= margin * 2 {
        return Vec::new();
    }

    // Stage 1: Coarse stride-2 bright saturated team-ring scan (ignores muted Winter Rift river/base)
    let mut raw_cands: [Vec<(f32, i32, i32)>; 2] = [Vec::new(), Vec::new()];
    let mut cy = margin;
    while cy < height - margin {
        let mut cx = margin;
        while cx < width - margin {
            let mut best_blue = 0u32;
            let mut best_red = 0u32;
            for ring in &rings {
                let mut b_hits = 0u32;
                let mut r_hits = 0u32;
                for &(rx, ry) in ring {
                    let px = (cx as i32 + rx) as usize;
                    let py = (cy as i32 + ry) as usize;
                    let idx = py * stride + px * channels;
                    let b = buf[idx] as i32;
                    let g = buf[idx + 1] as i32;
                    let r = buf[idx + 2] as i32;
                    if b >= 150 && b - r >= 70 {
                        b_hits += 1;
                    } else if r >= 150 && r - b >= 65 && r - g >= 35 {
                        r_hits += 1;
                    }
                }
                if b_hits > best_blue {
                    best_blue = b_hits;
                }
                if r_hits > best_red {
                    best_red = r_hits;
                }
            }
            if best_blue >= 5 {
                raw_cands[0].push((best_blue as f32 / 24.0, cx as i32, cy as i32));
            }
            if best_red >= 5 {
                raw_cands[1].push((best_red as f32 / 24.0, cx as i32, cy as i32));
            }
            cx += 2;
        }
        cy += 2;
    }

    // Non-maximum suppression per team (radius 6 px, generous top 96 cap prevents terrain eviction)
    let mut nms_cands: [Vec<(i32, i32)>; 2] = [Vec::new(), Vec::new()];
    for team in 0..2 {
        let list = &mut raw_cands[team];
        list.sort_by(|a, b| b.0.partial_cmp(&a.0).unwrap_or(std::cmp::Ordering::Equal));
        for &(_, cx, cy) in list.iter() {
            if nms_cands[team].len() >= 96 {
                break;
            }
            let too_close = nms_cands[team]
                .iter()
                .any(|&(ox, oy)| (cx - ox) * (cx - ox) + (cy - oy) * (cy - oy) <= 36);
            if !too_close {
                nms_cands[team].push((cx, cy));
            }
        }
    }

    // Also seed previous positions as candidates (helps when two icons overlap and partially hide a ring)
    for t in &prep {
        if let Some((px, py)) = t.prev_xy {
            let cx = (px * (width as f32)).round() as i32;
            let cy = ((1.0 - py) * (height as f32)).round() as i32;
            if cx >= margin as i32
                && cx < (width - margin) as i32
                && cy >= margin as i32
                && cy < (height - margin) as i32
            {
                let team = (t.team_id as usize).min(1);
                let exists = nms_cands[team]
                    .iter()
                    .any(|&(ox, oy)| (cx - ox).abs() <= 4 && (cy - oy).abs() <= 4);
                if !exists {
                    nms_cands[team].push((cx, cy));
                }
            }
        }
    }

    // Helper: extract normalized circular patch at (cx, cy) into reusable buffer
    let n_vals = inner_offsets.len() * 3;
    let mut patch_buf = vec![0.0f32; n_vals];

    let eval_patch = |cx: i32, cy: i32, dst: &mut [f32]| -> bool {
        let mut mean = 0.0f32;
        let mut k = 0usize;
        for &(dx, dy, _) in &inner_offsets {
            let px = (cx + dx) as usize;
            let py = (cy + dy) as usize;
            let idx = py * stride + px * channels;
            let b = buf[idx] as f32;
            let g = buf[idx + 1] as f32;
            let r = buf[idx + 2] as f32;
            dst[k] = r;
            dst[k + 1] = g;
            dst[k + 2] = b;
            mean += r + g + b;
            k += 3;
        }
        mean /= dst.len() as f32;
        let mut energy = 0.0f32;
        for v in dst.iter_mut() {
            *v -= mean;
            energy += (*v) * (*v);
        }
        let denom = energy.sqrt();
        if denom < 1e-3 {
            return false;
        }
        for v in dst.iter_mut() {
            *v /= denom;
        }
        true
    };

    // Stage 2: Score every (template, candidate) pair with 1-px local refinement
    let mut matches: Vec<(f32, usize, usize, i32, i32)> = Vec::new();
    for (t_idx, tmpl) in prep.iter().enumerate() {
        let team = (tmpl.team_id as usize).min(1);
        for (c_idx, &(base_cx, base_cy)) in nms_cands[team].iter().enumerate() {
            let mut best_zncc = -1.0f32;
            let mut best_xy = (base_cx, base_cy);
            for dy in -1..=1 {
                for dx in -1..=1 {
                    let cx = base_cx + dx;
                    let cy = base_cy + dy;
                    if cx < half || cy < half || (cx + half) >= width as i32 || (cy + half) >= height as i32 {
                        continue;
                    }
                    if !eval_patch(cx, cy, &mut patch_buf) {
                        continue;
                    }
                    let mut dot = 0.0f32;
                    for (a, b) in tmpl.norm_rgb.iter().zip(patch_buf.iter()) {
                        dot += a * b;
                    }
                    if dot > best_zncc {
                        best_zncc = dot;
                        best_xy = (cx, cy);
                    }
                }
            }
            if best_zncc >= min_score {
                let nx = (best_xy.0 as f32) / (width as f32);
                let ny = 1.0 - (best_xy.1 as f32) / (height as f32);
                let mut adj = best_zncc;
                if let Some((px, py)) = tmpl.prev_xy {
                    let d = ((nx - px).powi(2) + (ny - py).powi(2)).sqrt();
                    if d <= 0.10 {
                        adj += 0.04;
                    }
                }
                matches.push((adj, t_idx, c_idx, best_xy.0, best_xy.1));
            }
        }
    }

    // Greedy 1-to-1 assignment (highest ZNCC first; each template & candidate used at most once)
    matches.sort_by(|a, b| b.0.partial_cmp(&a.0).unwrap_or(std::cmp::Ordering::Equal));
    let mut used_tmpl = vec![false; prep.len()];
    let mut used_cand: [Vec<bool>; 2] = [vec![false; nms_cands[0].len()], vec![false; nms_cands[1].len()]];
    let mut out: Vec<(usize, f32, f32, f32)> = Vec::new();

    for (score, t_idx, c_idx, cx, cy) in matches {
        let team = (prep[t_idx].team_id as usize).min(1);
        if used_tmpl[t_idx] || used_cand[team][c_idx] {
            continue;
        }
        used_tmpl[t_idx] = true;
        used_cand[team][c_idx] = true;
        let nx = ((cx as f32) / (width as f32)).clamp(0.0, 1.0);
        let ny = (1.0 - (cy as f32) / (height as f32)).clamp(0.0, 1.0);
        out.push((prep[t_idx].slot_id, nx, ny, score.min(1.0)));
    }
    out
}

#[pymodule]
fn _cv_native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(measure_bar_fill_ratio_raw, m)?)?;
    m.add_function(wrap_pyfunction!(detect_ult_orb_ready_raw, m)?)?;
    m.add_function(wrap_pyfunction!(detect_summoner_ready_raw, m)?)?;
    m.add_function(wrap_pyfunction!(extract_sidebar_metrics, m)?)?;
    m.add_function(wrap_pyfunction!(locate_minimap_champions, m)?)?;
    Ok(())
}

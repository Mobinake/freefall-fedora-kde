//! Pixels: X11 ZPixmap (or PipeWire BGRx/RGBx) rows to RGB, a black canvas
//! that only the target's windows are pasted on (Private mode), downscaling
//! and JPEG. Pure, so it is tested on any OS.

/// How one pixel is laid out in the source image.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct PixelFormat {
    /// 24 or 32 (X11 depth 24 and 32 visuals use 32; some servers pack 24).
    pub bits_per_pixel: u8,
    pub red_mask: u32,
    pub green_mask: u32,
    pub blue_mask: u32,
    /// Image byte order: true for LSBFirst (little endian).
    pub lsb_first: bool,
}

impl PixelFormat {
    /// The common X11 TrueColor layout on little-endian machines (BGRX bytes).
    pub const BGRX: PixelFormat = PixelFormat {
        bits_per_pixel: 32,
        red_mask: 0x00ff_0000,
        green_mask: 0x0000_ff00,
        blue_mask: 0x0000_00ff,
        lsb_first: true,
    };
    /// PipeWire `RGBx` / `RGBA` (bytes R, G, B, X).
    pub const RGBX: PixelFormat = PixelFormat {
        bits_per_pixel: 32,
        red_mask: 0x0000_00ff,
        green_mask: 0x0000_ff00,
        blue_mask: 0x00ff_0000,
        lsb_first: true,
    };
}

fn channel(pixel: u32, mask: u32) -> u8 {
    if mask == 0 {
        return 0;
    }
    let shift = mask.trailing_zeros();
    let bits = (mask >> shift).count_ones();
    let v = (pixel & mask) >> shift;
    if bits >= 8 {
        (v >> (bits - 8)) as u8
    } else {
        ((v * 255) / ((1 << bits) - 1)) as u8
    }
}

/// Rows of `stride` bytes to tightly packed RGB.
pub fn to_rgb(data: &[u8], width: u32, height: u32, stride: usize, f: PixelFormat) -> Result<Vec<u8>, String> {
    let bytes = match f.bits_per_pixel {
        32 => 4,
        24 => 3,
        other => return Err(format!("unsupported pixel size: {other} bits")),
    };
    let (w, h) = (width as usize, height as usize);
    if stride < w * bytes || data.len() < stride * h.saturating_sub(1) + w * bytes {
        return Err("short image".into());
    }
    let mut out = Vec::with_capacity(w * h * 3);
    for y in 0..h {
        let row = &data[y * stride..y * stride + w * bytes];
        // The common X11 and PipeWire layouts already have byte-sized channels.
        // Drop the fourth byte without assembling a word and decoding three masks per pixel.
        if f == PixelFormat::BGRX {
            out.extend(row.chunks_exact(4).flat_map(|p| [p[2], p[1], p[0]]));
            continue;
        }
        if f == PixelFormat::RGBX {
            out.extend(row.chunks_exact(4).flat_map(|p| [p[0], p[1], p[2]]));
            continue;
        }
        for px in row.chunks_exact(bytes) {
            let mut v = 0u32;
            for (i, b) in px.iter().enumerate() {
                let shift = if f.lsb_first { 8 * i } else { 8 * (bytes - 1 - i) };
                v |= (*b as u32) << shift;
            }
            out.extend_from_slice(&[
                channel(v, f.red_mask),
                channel(v, f.green_mask),
                channel(v, f.blue_mask),
            ]);
        }
    }
    Ok(out)
}

/// X11 scanline length in bytes for a ZPixmap row.
pub fn x11_stride(width: u32, bits_per_pixel: u8, scanline_pad: u8) -> usize {
    let bits = width as usize * bits_per_pixel as usize;
    let pad = scanline_pad.max(8) as usize;
    bits.div_ceil(pad) * pad / 8
}

/// An RGB image. Private-mode frames start black: only the target's pixels
/// are pasted in, so nothing else can show.
#[derive(Debug, Clone, PartialEq)]
pub struct Canvas {
    pub width: u32,
    pub height: u32,
    pub rgb: Vec<u8>,
}

impl Canvas {
    pub fn black(width: u32, height: u32) -> Canvas {
        Canvas {
            width,
            height,
            rgb: vec![0; width as usize * height as usize * 3],
        }
    }

    /// Paste `src` (RGB, `sw` x `sh`) with its top-left at (`dx`, `dy`) in
    /// canvas pixels, writing only inside `clip` (`[x, y, w, h]`, canvas
    /// pixels). Returns the number of pixels written.
    pub fn paste(&mut self, src: &[u8], sw: u32, sh: u32, dx: i64, dy: i64, clip: [i64; 4]) -> usize {
        let x1 = dx.max(clip[0]).max(0);
        let y1 = dy.max(clip[1]).max(0);
        let x2 = (dx + sw as i64).min(clip[0] + clip[2]).min(self.width as i64);
        let y2 = (dy + sh as i64).min(clip[1] + clip[3]).min(self.height as i64);
        if x2 <= x1 || y2 <= y1 || src.len() < sw as usize * sh as usize * 3 {
            return 0;
        }
        let n = (x2 - x1) as usize;
        for y in y1..y2 {
            let s = (((y - dy) as usize) * sw as usize + (x1 - dx) as usize) * 3;
            let d = ((y as usize) * self.width as usize + x1 as usize) * 3;
            self.rgb[d..d + n * 3].copy_from_slice(&src[s..s + n * 3]);
        }
        n * (y2 - y1) as usize
    }

    /// Resize with pixel-center bilinear interpolation preserving aspect ratio
    /// when wider than `max_w`.
    pub fn fit_width(self, max_w: u32) -> Canvas {
        if self.width <= max_w || max_w == 0 || self.width == 0 || self.height == 0 {
            return self;
        }
        let src_w = self.width as usize;
        let src_h = self.height as usize;
        let dst_w = max_w as usize;
        let dst_h = ((self.height as f64 * (max_w as f64 / self.width as f64)).round() as usize).max(1);
        let scale_x = src_w as f64 / dst_w as f64;
        let scale_y = src_h as f64 / dst_h as f64;
        let max_sx = (src_w - 1) as f64;
        let max_sy = (src_h - 1) as f64;
        let mut rgb = vec![0u8; dst_w * dst_h * 3];
        for y in 0..dst_h {
            let sy = ((y as f64 + 0.5) * scale_y - 0.5).clamp(0.0, max_sy);
            let y0 = sy.floor() as usize;
            let y1 = (y0 + 1).min(src_h - 1);
            let fy = sy - y0 as f64;
            let wy0 = 1.0 - fy;
            for x in 0..dst_w {
                let sx = ((x as f64 + 0.5) * scale_x - 0.5).clamp(0.0, max_sx);
                let x0 = sx.floor() as usize;
                let x1 = (x0 + 1).min(src_w - 1);
                let fx = sx - x0 as f64;
                let wx0 = 1.0 - fx;
                let p00 = (y0 * src_w + x0) * 3;
                let p10 = (y0 * src_w + x1) * 3;
                let p01 = (y1 * src_w + x0) * 3;
                let p11 = (y1 * src_w + x1) * 3;
                let d = (y * dst_w + x) * 3;
                for c in 0..3 {
                    let top = self.rgb[p00 + c] as f64 * wx0 + self.rgb[p10 + c] as f64 * fx;
                    let bot = self.rgb[p01 + c] as f64 * wx0 + self.rgb[p11 + c] as f64 * fx;
                    rgb[d + c] = (top * wy0 + bot * fy).round().clamp(0.0, 255.0) as u8;
                }
            }
        }
        Canvas {
            width: dst_w as u32,
            height: dst_h as u32,
            rgb,
        }
    }

    /// Extract a sub-rectangle `[x, y, w, h]` in canvas pixels onto a new canvas.
    pub fn crop(&self, rect: [i64; 4]) -> Canvas {
        let w = rect[2].max(1) as u32;
        let h = rect[3].max(1) as u32;
        let mut out = Canvas::black(w, h);
        out.paste(
            &self.rgb,
            self.width,
            self.height,
            -rect[0],
            -rect[1],
            [0, 0, w as i64, h as i64],
        );
        out
    }

    /// Blend a subtle semitransparent ring centered at `(cx, cy)` in canvas
    /// pixels so the model can see where the last click landed. Returns the
    /// number of blended pixels.
    pub fn draw_last_click_ring(&mut self, cx: f64, cy: f64) -> usize {
        if !cx.is_finite() || !cy.is_finite() || self.width == 0 || self.height == 0 {
            return 0;
        }
        const RADIUS: f64 = 14.0;
        const HALF_STROKE: f64 = 1.5;
        const FEATHER: f64 = 1.0;
        const PEAK_ALPHA: f64 = 0.45;
        const COLOR: [f64; 3] = [255.0, 68.0, 58.0];
        let reach = RADIUS + HALF_STROKE + FEATHER;
        let x0 = ((cx - reach).floor().max(0.0) as usize).min(self.width as usize);
        let y0 = ((cy - reach).floor().max(0.0) as usize).min(self.height as usize);
        let x1 = ((cx + reach).ceil().max(0.0) as usize).min(self.width as usize);
        let y1 = ((cy + reach).ceil().max(0.0) as usize).min(self.height as usize);
        let mut touched = 0usize;
        for y in y0..y1 {
            let dy = (y as f64 + 0.5) - cy;
            for x in x0..x1 {
                let dx = (x as f64 + 0.5) - cx;
                let dist = (dx * dx + dy * dy).sqrt();
                let edge = (dist - RADIUS).abs() - HALF_STROKE;
                if edge >= FEATHER {
                    continue;
                }
                let coverage = if edge <= 0.0 { 1.0 } else { 1.0 - edge / FEATHER };
                let alpha = PEAK_ALPHA * coverage;
                let inv = 1.0 - alpha;
                let idx = (y * self.width as usize + x) * 3;
                for (c, &tint) in COLOR.iter().enumerate() {
                    let base = self.rgb[idx + c] as f64;
                    self.rgb[idx + c] = (base * inv + tint * alpha).round().clamp(0.0, 255.0) as u8;
                }
                touched += 1;
            }
        }
        touched
    }

    /// Draw the subtle last-click feedback ring if `last_click` occurred less
    /// than [`LAST_CLICK_RING_TTL`] before `now`, mapping global coordinates
    /// into this canvas's `region`.
    pub fn draw_last_click_ring_global(
        &mut self,
        last_click: Option<([f64; 2], std::time::Instant)>,
        region: [f64; 4],
        now: std::time::Instant,
    ) -> usize {
        let Some(([gx, gy], at)) = last_click else {
            return 0;
        };
        if now.saturating_duration_since(at) >= LAST_CLICK_RING_TTL || region[2] <= 0.0 || region[3] <= 0.0 {
            return 0;
        }
        let cx = (gx - region[0]) * self.width as f64 / region[2];
        let cy = (gy - region[1]) * self.height as f64 / region[3];
        if cx < 0.0 || cy < 0.0 || cx >= self.width as f64 || cy >= self.height as f64 {
            return 0;
        }
        self.draw_last_click_ring(cx, cy)
    }

    pub fn jpeg(&self, quality: u8) -> Result<Vec<u8>, String> {
        let (w, h) = (u16::try_from(self.width), u16::try_from(self.height));
        let (Ok(w), Ok(h)) = (w, h) else {
            return Err("frame too large for JPEG".into());
        };
        let mut out = Vec::new();
        jpeg_encoder::Encoder::new(&mut out, quality)
            .encode(&self.rgb, w, h, jpeg_encoder::ColorType::Rgb)
            .map_err(|e| format!("jpeg: {e}"))?;
        Ok(out)
    }
}

/// Global points `[x, y, w, h]` to canvas pixels for a canvas showing `region`.
pub fn to_canvas(rect: [f64; 4], region: [f64; 4], size: [u32; 2]) -> [i64; 4] {
    let sx = size[0] as f64 / region[2];
    let sy = size[1] as f64 / region[3];
    let x = ((rect[0] - region[0]) * sx).round() as i64;
    let y = ((rect[1] - region[1]) * sy).round() as i64;
    [x, y, (rect[2] * sx).round() as i64, (rect[3] * sy).round() as i64]
}

/// Bytes a `width` x `height` frame of 32-bit pixels spans at `stride` bytes
/// per row (the last row needs no padding). Returns `None` on overflow, zero
/// dimensions, or a stride narrower than one row.
pub fn frame_bytes(width: usize, height: usize, stride: usize) -> Option<usize> {
    let row = width.checked_mul(4)?;
    if width == 0 || height == 0 || stride < row {
        return None;
    }
    stride.checked_mul(height - 1)?.checked_add(row)
}

/// Whether a frame of 32-bit pixels shows anything: at least one pixel inside
/// `width` x `height` has a colour byte that is not zero. The fourth byte of a
/// pixel (padding or alpha) is ignored, and so are the stride bytes past each
/// row. A buffer the compositor has not drawn into yet is all zeros, so it is
/// black here. A frame too short for its size counts as not drawn.
///
/// Private mode sends a window's frame only once this holds (fail closed).
pub fn is_drawn(data: &[u8], width: u32, height: u32, stride: usize) -> bool {
    let (w, h) = (width as usize, height as usize);
    let Some(need) = frame_bytes(w, h, stride) else {
        return false;
    };
    if data.len() < need {
        return false;
    }
    (0..h).any(|y| {
        data[y * stride..y * stride + w * 4]
            .chunks_exact(4)
            .any(|p| p[0] != 0 || p[1] != 0 || p[2] != 0)
    })
}

/// The end of `len` bytes at `start` in a file of `file_len` bytes, if all
/// bytes lie inside the file.
pub fn span_in(start: usize, len: usize, file_len: u64) -> Option<usize> {
    let end = start.checked_add(len)?;
    (len > 0 && (end as u64) <= file_len).then_some(end)
}

/// The file offset of `len` bytes at `offset` inside one memfd buffer starting
/// at `mapoffset` with `maxsize` bytes. Rejects chunks that cross `maxsize` so
/// one buffer never reads into another.
pub fn buffer_start(mapoffset: u32, maxsize: u32, offset: usize, len: usize) -> Option<usize> {
    span_in(offset, len, u64::from(maxsize))?;
    (mapoffset as usize).checked_add(offset)
}

/// Frames wider than this are scaled down before encoding, unless
/// `--max-width` says otherwise (`set_frame_width`).
pub const MAX_FRAME_WIDTH: u32 = 1920;

/// The width cap this run uses: MAX_FRAME_WIDTH, or `--max-width N`. A slow
/// model on this computer answers much sooner with smaller screenshots
/// (public #1225). `Canvas::fit_width` uses exact bilinear interpolation to
/// preserve aspect ratio.
static FRAME_WIDTH: std::sync::atomic::AtomicU32 = std::sync::atomic::AtomicU32::new(MAX_FRAME_WIDTH);

pub fn frame_width() -> u32 {
    FRAME_WIDTH.load(std::sync::atomic::Ordering::Relaxed)
}

pub fn set_frame_width(width: u32) {
    FRAME_WIDTH.store(width, std::sync::atomic::Ordering::Relaxed);
}

/// Default JPEG encoding quality (higher preserves small UI text for VLMs).
pub const JPEG_QUALITY: u8 = 85;
pub const JPEG_QUALITY_MIN: u8 = 50;
pub const JPEG_QUALITY_MAX: u8 = 95;

static CURRENT_JPEG_QUALITY: std::sync::atomic::AtomicU8 = std::sync::atomic::AtomicU8::new(JPEG_QUALITY);

pub fn jpeg_quality() -> u8 {
    CURRENT_JPEG_QUALITY.load(std::sync::atomic::Ordering::Relaxed)
}

pub fn set_jpeg_quality(quality: u8) {
    let clamped = quality.clamp(JPEG_QUALITY_MIN, JPEG_QUALITY_MAX);
    CURRENT_JPEG_QUALITY.store(clamped, std::sync::atomic::Ordering::Relaxed);
}

/// Whether full-screen capture crops combined multi-monitor desktops to the
/// active monitor (default `true`).
static ACTIVE_MONITOR_ONLY: std::sync::atomic::AtomicBool = std::sync::atomic::AtomicBool::new(true);

pub fn active_monitor_only() -> bool {
    ACTIVE_MONITOR_ONLY.load(std::sync::atomic::Ordering::Relaxed)
}

pub fn set_active_monitor_only(enabled: bool) {
    ACTIVE_MONITOR_ONLY.store(enabled, std::sync::atomic::Ordering::Relaxed);
}

/// Maximum age for drawing the subtle last-click feedback ring.
pub const LAST_CLICK_RING_TTL: std::time::Duration = std::time::Duration::from_secs(10);

/// Block edge length (pixels) for [`LumaDiffTracker`].
const DIFF_BLOCK_SIZE: usize = 8;
/// Minimum mean absolute luma delta across a block to mark it dirty.
const DIFF_BLOCK_MEAN_THRESHOLD: u32 = 6;
/// Minimum single-pixel absolute luma delta inside a block to mark it dirty.
const DIFF_PIXEL_MAX_THRESHOLD: u8 = 14;

/// Tracks dirty 8x8 luma blocks between consecutive RGB frames.
///
/// Computes integer luma `(77*R + 150*G + 29*B) >> 8` sequentially per row and
/// updates the stored luma plane in place so repeated 1920x1080 comparisons do
/// not allocate after the first frame.
#[derive(Debug, Default, Clone)]
pub struct LumaDiffTracker {
    width: u32,
    height: u32,
    prev_luma: Vec<u8>,
    block_sums: Vec<u32>,
    block_maxs: Vec<u8>,
}

impl LumaDiffTracker {
    pub fn new() -> Self {
        Self::default()
    }

    #[inline]
    fn rgb_luma(r: u8, g: u8, b: u8) -> u8 {
        // Max value is (77 + 150 + 29) * 255 = 65280, which fits in u16 for
        // wider SIMD auto-vectorization.
        ((77u16 * r as u16 + 150u16 * g as u16 + 29u16 * b as u16) >> 8) as u8
    }

    /// Compare `canvas` against the previous frame and return the tight
    /// bounding box `[x, y, w, h]` of changed 8x8 blocks in final frame pixel
    /// coordinates.
    ///
    /// Returns `None` on the first frame, after a dimension change, or for an
    /// empty/short canvas. Returns `Some(vec![])` when no block crossed the
    /// diff threshold.
    pub fn diff_canvas(&mut self, canvas: &Canvas) -> Option<Vec<i64>> {
        let w = canvas.width as usize;
        let h = canvas.height as usize;
        let needed_rgb = w.checked_mul(h)?.checked_mul(3)?;
        if w == 0 || h == 0 || canvas.rgb.len() < needed_rgb {
            self.width = 0;
            self.height = 0;
            self.prev_luma.clear();
            return None;
        }
        let blocks_x = w.div_ceil(DIFF_BLOCK_SIZE);
        let pixels = w * h;
        if self.width != canvas.width || self.height != canvas.height || self.prev_luma.len() != pixels {
            self.width = canvas.width;
            self.height = canvas.height;
            self.prev_luma.clear();
            self.prev_luma.reserve(pixels);
            for px in canvas.rgb[..needed_rgb].chunks_exact(3) {
                self.prev_luma.push(Self::rgb_luma(px[0], px[1], px[2]));
            }
            self.block_sums.resize(blocks_x, 0);
            self.block_maxs.resize(blocks_x, 0);
            return None;
        }
        self.block_sums.resize(blocks_x, 0);
        self.block_maxs.resize(blocks_x, 0);

        let mut dirty = false;
        let mut min_bx = blocks_x;
        let mut max_bx = 0usize;
        let mut min_by = h.div_ceil(DIFF_BLOCK_SIZE);
        let mut max_by = 0usize;

        let full_blocks_x = w / DIFF_BLOCK_SIZE;
        let tail_x = full_blocks_x * DIFF_BLOCK_SIZE;
        for y in 0..h {
            let local_y = y & (DIFF_BLOCK_SIZE - 1);
            if local_y == 0 {
                self.block_sums.fill(0);
                self.block_maxs.fill(0);
            }
            let row_rgb = &canvas.rgb[y * w * 3..(y + 1) * w * 3];
            let row_prev = &mut self.prev_luma[y * w..(y + 1) * w];
            let (full_rgb, rem_rgb) = row_rgb.split_at(tail_x * 3);
            let (full_prev, rem_prev) = row_prev.split_at_mut(tail_x);
            for (((rgb_blk, prev_blk), sum), max_d) in full_rgb
                .chunks_exact(DIFF_BLOCK_SIZE * 3)
                .zip(full_prev.chunks_exact_mut(DIFF_BLOCK_SIZE))
                .zip(self.block_sums[..full_blocks_x].iter_mut())
                .zip(self.block_maxs[..full_blocks_x].iter_mut())
            {
                let mut s = 0u32;
                let mut m = *max_d;
                for (px, prev) in rgb_blk.chunks_exact(3).zip(prev_blk.iter_mut()) {
                    let luma = Self::rgb_luma(px[0], px[1], px[2]);
                    let diff = luma.abs_diff(*prev);
                    if diff != 0 {
                        *prev = luma;
                        s += diff as u32;
                        if diff > m {
                            m = diff;
                        }
                    }
                }
                *sum += s;
                *max_d = m;
            }
            if !rem_prev.is_empty() {
                let mut s = 0u32;
                let mut m = self.block_maxs[full_blocks_x];
                for (px, prev) in rem_rgb.chunks_exact(3).zip(rem_prev.iter_mut()) {
                    let luma = Self::rgb_luma(px[0], px[1], px[2]);
                    let diff = luma.abs_diff(*prev);
                    if diff != 0 {
                        *prev = luma;
                        s += diff as u32;
                        if diff > m {
                            m = diff;
                        }
                    }
                }
                self.block_sums[full_blocks_x] += s;
                self.block_maxs[full_blocks_x] = m;
            }
            if local_y == DIFF_BLOCK_SIZE - 1 || y + 1 == h {
                let by = y / DIFF_BLOCK_SIZE;
                let bh = local_y + 1;
                for bx in 0..blocks_x {
                    let x0 = bx * DIFF_BLOCK_SIZE;
                    let bw = (x0 + DIFF_BLOCK_SIZE).min(w) - x0;
                    let px_count = (bw * bh) as u32;
                    if self.block_sums[bx] >= DIFF_BLOCK_MEAN_THRESHOLD * px_count
                        || self.block_maxs[bx] >= DIFF_PIXEL_MAX_THRESHOLD
                    {
                        dirty = true;
                        if bx < min_bx {
                            min_bx = bx;
                        }
                        if bx > max_bx {
                            max_bx = bx;
                        }
                        if by < min_by {
                            min_by = by;
                        }
                        if by > max_by {
                            max_by = by;
                        }
                    }
                }
            }
        }

        if !dirty {
            return Some(Vec::new());
        }
        let x = (min_bx * DIFF_BLOCK_SIZE) as i64;
        let y = (min_by * DIFF_BLOCK_SIZE) as i64;
        let x2 = ((max_bx + 1) * DIFF_BLOCK_SIZE).min(w) as i64;
        let y2 = ((max_by + 1) * DIFF_BLOCK_SIZE).min(h) as i64;
        Some(vec![x, y, x2 - x, y2 - y])
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn common_layouts_ignore_alpha_and_padding_between_rows() {
        let data = [
            1, 2, 3, 91, 4, 5, 6, 92, 81, 82, 83, // two pixels and three padding bytes
            7, 8, 9, 93, 10, 11, 12, 94, // no padding after the last row
        ];
        for (format, expected) in [
            (PixelFormat::BGRX, [3, 2, 1, 6, 5, 4, 9, 8, 7, 12, 11, 10]),
            (PixelFormat::RGBX, [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12]),
        ] {
            assert_eq!(to_rgb(&data, 2, 2, 11, format).unwrap(), expected);
            assert!(to_rgb(&data[..18], 2, 2, 11, format).is_err());
            assert!(to_rgb(&data, 2, 2, 7, format).is_err());
        }
    }

    #[test]
    fn packed_bgr_keeps_its_three_byte_pixels() {
        let bgr = PixelFormat {
            bits_per_pixel: 24,
            ..PixelFormat::BGRX
        };
        assert_eq!(to_rgb(&[1, 2, 3, 4, 5, 6], 2, 1, 6, bgr).unwrap(), [3, 2, 1, 6, 5, 4]);
    }

    #[test]
    fn converts_x11_and_pipewire_layouts() {
        // Two BGRX pixels: red, then blue; 4 bytes of row padding.
        let data = [0, 0, 255, 0, 255, 0, 0, 0, 9, 9, 9, 9];
        assert_eq!(
            to_rgb(&data, 2, 1, 12, PixelFormat::BGRX).unwrap(),
            vec![255, 0, 0, 0, 0, 255]
        );
        let rgbx = [10, 20, 30, 0];
        assert_eq!(to_rgb(&rgbx, 1, 1, 4, PixelFormat::RGBX).unwrap(), vec![10, 20, 30]);
        let msb = PixelFormat {
            lsb_first: false,
            ..PixelFormat::BGRX
        };
        assert_eq!(to_rgb(&[0, 1, 2, 3], 1, 1, 4, msb).unwrap(), vec![1, 2, 3]);
        let rgb565 = PixelFormat {
            bits_per_pixel: 32,
            red_mask: 0xf800,
            green_mask: 0x07e0,
            blue_mask: 0x1f,
            lsb_first: true,
        };
        assert_eq!(
            to_rgb(&[0xff, 0xff, 0, 0], 1, 1, 4, rgb565).unwrap(),
            vec![255, 255, 255]
        );
        assert!(
            to_rgb(&data, 4, 1, 12, PixelFormat::BGRX).is_err(),
            "row longer than the stride"
        );
        assert!(to_rgb(&data, 3, 2, 12, PixelFormat::BGRX).is_err(), "short image");
        assert!(
            to_rgb(
                &data,
                1,
                1,
                4,
                PixelFormat {
                    bits_per_pixel: 16,
                    ..PixelFormat::BGRX
                }
            )
            .is_err()
        );
        assert_eq!(x11_stride(3, 32, 32), 12);
        assert_eq!(x11_stride(3, 24, 32), 12);
    }

    #[test]
    fn frame_and_buffer_sizes() {
        assert_eq!(frame_bytes(1920, 1080, 7680), Some(8_294_400));
        assert_eq!(frame_bytes(4, 2, 20), Some(36), "no padding after the last row");
        assert_eq!(frame_bytes(4, 2, 8), None, "row wider than stride");
        assert_eq!(frame_bytes(0, 2, 8), None);
        assert_eq!(frame_bytes(2, 0, 8), None);
        assert_eq!(frame_bytes(usize::MAX, 2, usize::MAX), None);
        assert_eq!(span_in(10, 5, 100), Some(15));
        assert_eq!(span_in(95, 5, 100), Some(100));
        assert_eq!(span_in(98, 5, 100), None, "past end of file");
        assert_eq!(span_in(0, 0, 100), None);
        assert_eq!(span_in(usize::MAX, 1, u64::MAX), None);
        assert_eq!(buffer_start(4096, 100, 10, 90), Some(4106));
        assert_eq!(buffer_start(0, 100, 0, 100), Some(0));
        assert_eq!(buffer_start(4096, 100, 10, 91), None, "crosses buffer limit");
        assert_eq!(buffer_start(4096, 100, 100, 1), None, "starts past buffer");
        assert_eq!(buffer_start(0, 100, 0, 0), None);
        assert_eq!(buffer_start(u32::MAX, u32::MAX, usize::MAX, 1), None);
    }

    #[test]
    fn drawn_means_a_colour_byte_is_set() {
        // 2x2, stride 12 (4 bytes of row padding).
        let mut f = vec![0u8; 12 + 8];
        assert!(!is_drawn(&f, 2, 2, 12), "all zeros is an undrawn buffer");
        f[3] = 0xff;
        f[7] = 0xff;
        assert!(
            !is_drawn(&f, 2, 2, 12),
            "opaque black (alpha or padding only) is not drawn"
        );
        f[8] = 9;
        assert!(!is_drawn(&f, 2, 2, 12), "row padding is ignored");
        f[13] = 1;
        assert!(is_drawn(&f, 2, 2, 12), "one coloured pixel in the last row");
        assert!(!is_drawn(&f[..19], 2, 2, 12), "short buffer");
        assert!(!is_drawn(&f, 0, 2, 12));
        assert!(!is_drawn(&f, 4, 2, 12), "stride narrower than a row");
    }

    #[test]
    fn paste_writes_only_inside_the_clip() {
        let mut c = Canvas::black(4, 4);
        let white = vec![255u8; 3 * 3 * 3];
        // A 3x3 window at (1,1), but only its top-left 2x2 is the target's.
        assert_eq!(c.paste(&white, 3, 3, 1, 1, [1, 1, 2, 2]), 4);
        let lit: Vec<usize> = (0..16).filter(|i| c.rgb[i * 3] == 255).collect();
        assert_eq!(lit, vec![5, 6, 9, 10]);
        assert_eq!(c.paste(&white, 3, 3, 10, 10, [0, 0, 4, 4]), 0, "outside the canvas");
        assert_eq!(c.paste(&white[..5], 3, 3, 0, 0, [0, 0, 4, 4]), 0, "short source");
    }

    #[test]
    fn downscales_and_encodes_jpeg() {
        let mut c = Canvas::black(8, 4);
        c.rgb.iter_mut().step_by(3).for_each(|r| *r = 200);
        let small = c.fit_width(4);
        assert_eq!((small.width, small.height, small.rgb[0]), (4, 2, 200));
        let jpeg = small.jpeg(JPEG_QUALITY).unwrap();
        assert_eq!(&jpeg[..2], &[0xff, 0xd8]);
        assert_eq!(
            to_canvas([110.0, 120.0, 50.0, 40.0], [100.0, 100.0, 200.0, 100.0], [400, 200]),
            [20, 40, 100, 80]
        );
    }

    #[test]
    fn fit_width_bilinear_preserves_aspect_ratio_and_exact_sizes() {
        let hd = Canvas::black(1920, 1080);
        let kept = hd.fit_width(1920);
        assert_eq!((kept.width, kept.height), (1920, 1080));

        let qhd = Canvas::black(2560, 1440);
        let scaled = qhd.fit_width(1920);
        assert_eq!((scaled.width, scaled.height), (1920, 1080));

        let smaller = Canvas::black(1920, 1080).fit_width(1280);
        assert_eq!((smaller.width, smaller.height), (1280, 720));

        // 4x1 horizontal ramp [0, 100, 200, 255] resized to 2x1 interpolates pairs.
        let ramp = Canvas {
            width: 4,
            height: 1,
            rgb: vec![0, 0, 0, 100, 100, 100, 200, 200, 200, 255, 255, 255],
        };
        let out = ramp.fit_width(2);
        assert_eq!((out.width, out.height), (2, 1));
        assert_eq!(out.rgb, vec![50, 50, 50, 228, 228, 228]);
    }

    #[test]
    fn jpeg_quality_defaults_to_85_and_clamps() {
        assert_eq!(JPEG_QUALITY, 85);
        let before = jpeg_quality();
        set_jpeg_quality(10);
        assert_eq!(jpeg_quality(), 50);
        set_jpeg_quality(99);
        assert_eq!(jpeg_quality(), 95);
        set_jpeg_quality(78);
        assert_eq!(jpeg_quality(), 78);
        set_jpeg_quality(before);
    }

    #[test]
    fn draw_last_click_ring_blends_subtly_and_respects_ttl_and_bounds() {
        let mut c = Canvas {
            width: 64,
            height: 64,
            rgb: vec![20u8; 64 * 64 * 3],
        };
        let touched = c.draw_last_click_ring(32.0, 32.0);
        assert!(touched > 0);
        // Center stays untouched so target glyphs remain legible.
        let center = (32 * 64 + 32) * 3;
        assert_eq!(&c.rgb[center..center + 3], &[20, 20, 20]);
        // Pixel on the ring (dx=14, dy=0) shifts toward red while staying semitransparent.
        let rim = (32 * 64 + 46) * 3;
        assert!(c.rgb[rim] > 100 && c.rgb[rim] < 200, "r={}", c.rgb[rim]);
        assert!(c.rgb[rim + 1] > 20 && c.rgb[rim + 1] < 80, "g={}", c.rgb[rim + 1]);

        let mut expired = Canvas::black(64, 64);
        let now = std::time::Instant::now();
        let old = now - std::time::Duration::from_secs(11);
        assert_eq!(
            expired.draw_last_click_ring_global(Some(([32.0, 32.0], old)), [0.0, 0.0, 64.0, 64.0], now),
            0
        );
        let fresh = now - std::time::Duration::from_secs(2);
        assert!(expired.draw_last_click_ring_global(Some(([1952.0, 32.0], fresh)), [1920.0, 0.0, 64.0, 64.0], now) > 0);
        assert_eq!(
            expired.draw_last_click_ring_global(Some(([10.0, 10.0], fresh)), [1920.0, 0.0, 64.0, 64.0], now),
            0
        );
    }

    #[test]
    fn luma_diff_first_frame_and_dimension_change_return_none() {
        let mut tracker = LumaDiffTracker::new();
        let f1 = Canvas::black(64, 64);
        assert_eq!(tracker.diff_canvas(&f1), None);
        assert_eq!(tracker.diff_canvas(&f1), Some(vec![]));

        let resized = Canvas::black(80, 64);
        assert_eq!(tracker.diff_canvas(&resized), None);
        assert_eq!(tracker.diff_canvas(&resized), Some(vec![]));
    }

    #[test]
    fn luma_diff_ignores_subpixel_noise_and_detects_checkbox_toggle() {
        let mut tracker = LumaDiffTracker::new();
        let base = Canvas {
            width: 128,
            height: 128,
            rgb: vec![240u8; 128 * 128 * 3],
        };
        assert_eq!(tracker.diff_canvas(&base), None);

        // Uniform small noise below mean threshold (6) and max threshold (14).
        let mut noisy = base.clone();
        for (i, chunk) in noisy.rgb.chunks_exact_mut(3).enumerate() {
            let delta = (i % 5) as u8;
            chunk.fill(240 - delta);
        }
        assert_eq!(tracker.diff_canvas(&noisy), Some(vec![]));

        // Reset baseline then toggle a 16x16 checkbox at (32, 40) with a checkmark stroke.
        let mut tracker = LumaDiffTracker::new();
        assert_eq!(tracker.diff_canvas(&base), None);
        let mut checked = base.clone();
        for y in 40..56 {
            for x in 32..48 {
                let on_border = x == 32 || x == 47 || y == 40 || y == 55;
                let on_mark = (x - 32) == (y - 40) || (x - 32) + (y - 40) == 15;
                if on_border || on_mark {
                    let i = (y * 128 + x) * 3;
                    checked.rgb[i..i + 3].copy_from_slice(&[40, 120, 220]);
                }
            }
        }
        assert_eq!(tracker.diff_canvas(&checked), Some(vec![32, 40, 16, 16]));
    }

    #[test]
    fn luma_diff_ignores_blacked_out_region_and_clamps_edges() {
        let mut tracker = LumaDiffTracker::new();
        let mut f1 = Canvas {
            width: 100,
            height: 100,
            rgb: vec![180u8; 100 * 100 * 3],
        };
        let mut f2 = f1.clone();
        // Change inside the secret region before black_out.
        for y in 16..48 {
            for x in 16..48 {
                let i = (y * 100 + x) * 3;
                f2.rgb[i..i + 3].copy_from_slice(&[20, 250, 30]);
            }
        }
        let hide = [[16.0, 16.0, 32.0, 32.0]];
        freefall_client_core::privacy::black_out(&mut f1.rgb, 100, 100, 3, [0.0, 0.0, 100.0, 100.0], &hide);
        freefall_client_core::privacy::black_out(&mut f2.rgb, 100, 100, 3, [0.0, 0.0, 100.0, 100.0], &hide);
        assert_eq!(tracker.diff_canvas(&f1), None);
        assert_eq!(tracker.diff_canvas(&f2), Some(vec![]));

        // Edge pixel change clamps bounding box to final frame dimensions (100x100).
        let mut f3 = f2.clone();
        let edge = (99 * 100 + 99) * 3;
        f3.rgb[edge..edge + 3].copy_from_slice(&[0, 0, 0]);
        assert_eq!(tracker.diff_canvas(&f3), Some(vec![96, 96, 4, 4]));
    }

    #[test]
    fn luma_diff_1080p_smoke_and_release_budget() {
        let mut tracker = LumaDiffTracker::new();
        let f1 = Canvas {
            width: 1920,
            height: 1080,
            rgb: vec![128u8; 1920 * 1080 * 3],
        };
        assert_eq!(tracker.diff_canvas(&f1), None);

        let t0 = std::time::Instant::now();
        let got = tracker.diff_canvas(&f1);
        let elapsed = t0.elapsed();
        assert_eq!(got, Some(vec![]));
        eprintln!("1080p identical luma diff: {elapsed:?}");
        // Target is < 2 ms in release builds; debug builds run unoptimized.
        #[cfg(not(debug_assertions))]
        assert!(
            elapsed < std::time::Duration::from_millis(2),
            "1080p luma diff took {elapsed:?}, expected < 2ms"
        );
        #[cfg(debug_assertions)]
        let _ = elapsed;

        // Also verify worst-case full-screen change stays fast and tight.
        let f2 = Canvas {
            width: 1920,
            height: 1080,
            rgb: vec![200u8; 1920 * 1080 * 3],
        };
        let t1 = std::time::Instant::now();
        let got2 = tracker.diff_canvas(&f2);
        let elapsed2 = t1.elapsed();
        assert_eq!(got2, Some(vec![0, 0, 1920, 1080]));
        eprintln!("1080p full-change luma diff: {elapsed2:?}");
    }
}
